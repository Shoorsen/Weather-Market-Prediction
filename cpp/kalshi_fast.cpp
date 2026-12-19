// Low-latency Kalshi order placement over REST (Create Order V2), C++17 + OpenSSL.
//
// Hot-path design:
//   * Raw HTTP/1.1 over one persistent TLS socket: no HTTP library, no proxy
//   * Ed25519 signing via OpenSSL (tens of µs), reused signing context
//   * TCP_NODELAY, connection warmed before trading
//   * Whole request built into one reused buffer and sent with a single SSL_write
//
// Build:
//   g++ -O3 -march=native -flto -std=c++17 kalshi_fast.cpp -o kalshi-fast -lssl -lcrypto
//
// Usage:
//   KALSHI_KEY_ID=... KALSHI_KEY_PATH=key.pem [KALSHI_ENV=prod] ./kalshi-fast <TICKER> <bid|ask> <PRICE e.g. 0.5600> <COUNT e.g. 1.00> [tif]
//
// Benchmark mode (writes CSV to stdout, progress to stderr):
//   ./kalshi-fast --bench <TICKER> <N> > cpp.csv
//
// Gateway mode (for a strategy process; one command per line on stdin):
//   ./kalshi-fast --gateway
//   in:  ORDER <tag> <TICKER> <bid|ask> <PRICE> <COUNT> <tif>
//        PING
//   out: READY
//        RESULT <tag> <http_status> <round_trip_ms> <response body on one line>
//        RESULT <tag> -1 <round_trip_ms> UNKNOWN <client_order_id>   (connection lost mid-order)
//        RESULT <tag> 0 0 REJECTED <reason>                         (failed local validation)
//        PONG
//   Keeps the TLS connection warm while idle.
//
//   Places N post-only 1-contract bids at $0.01 (far from the market, so they rest
//   instead of filling), cancels each one, and logs the timing of every request.
//
// Defaults to the DEMO exchange. Set KALSHI_ENV=prod to trade real money.

#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>

#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cctype>
#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <poll.h>
#include <sstream>

namespace {

constexpr const char* PROD_HOST = "external-api.kalshi.com";
constexpr const char* DEMO_HOST = "external-api.demo.kalshi.co";
constexpr std::string_view ORDER_PATH = "/trade-api/v2/portfolio/events/orders";
constexpr std::string_view STATUS_PATH = "/trade-api/v2/exchange/status";

uint64_t now_ms() {
    using namespace std::chrono;
    return duration_cast<milliseconds>(system_clock::now().time_since_epoch()).count();
}

[[noreturn]] void die(const std::string& msg) {
    std::fprintf(stderr, "%s\n", msg.c_str());
    ERR_print_errors_fp(stderr);
    std::exit(1);
}

struct Order {
    std::string_view ticker, side, price, count, tif;
    bool post_only = false;
};

// Per-request timing breakdown, in microseconds.
struct Timing {
    double sign_us = 0, build_us = 0, write_us = 0, wait_us = 0;
    double total_us() const { return sign_us + build_us + write_us + wait_us; }
};

struct Response {
    int status = 0;
    std::string body;
};

class Kalshi {
public:
    Kalshi(const char* host, const char* port, std::string key_id, const char* key_path)
        : host_(host), port_(port), key_id_(std::move(key_id)) {
        FILE* f = std::fopen(key_path, "r");
        if (!f) die("cannot open key file");
        key_ = PEM_read_PrivateKey(f, nullptr, nullptr, nullptr);
        std::fclose(f);
        if (!key_ || EVP_PKEY_get_id(key_) != EVP_PKEY_ED25519)
            die("expected an Ed25519 private key (create an Ed25519 key in Kalshi)");

        ctx_ = SSL_CTX_new(TLS_client_method());
        SSL_CTX_set_min_proto_version(ctx_, TLS1_2_VERSION);
        SSL_CTX_set_default_verify_paths(ctx_);
        SSL_CTX_set_verify(ctx_, SSL_VERIFY_PEER, nullptr);
        md_ctx_ = EVP_MD_CTX_new();
        req_.reserve(1024);
        body_.reserve(512);
        msg_.reserve(128);
        resp_buf_.reserve(8192);
        run_id_ = now_ms();
        connect();
    }

    ~Kalshi() {
        disconnect();
        SSL_CTX_free(ctx_);
        EVP_MD_CTX_free(md_ctx_);
        EVP_PKEY_free(key_);
    }

    // Opens TLS ahead of time and exercises it, so the first order pays no handshakes.
    void warm() {
        for (int i = 0; i < 3; ++i) {
            Response r;
            send_request("GET", STATUS_PATH, {}, false, r);
        }
    }

    // Call from your event loop when idle so the socket never goes cold.
    void keepalive_if_idle(uint64_t idle_ms = 20000) {
        if (now_ms() - last_io_ms_ >= idle_ms) {
            Response r;
            if (!send_request("GET", STATUS_PATH, {}, false, r)) { reconnect(); }
        }
    }

    // Hot path. Returns false if the connection failed mid-request; the order's
    // state is then UNKNOWN: check by client_order_id, never blindly resend.
    bool place(const Order& o, Response& out, double& rtt_ms) {
        build_body(o);
        auto t0 = std::chrono::steady_clock::now();
        bool ok = send_request("POST", ORDER_PATH, body_, true, out);
        rtt_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
        if (!ok) reconnect();  // ready for the next order
        return ok;
    }

    const std::string& last_client_order_id() const { return coid_; }
    const Timing& timing() const { return tm_; }

    // Cancels one order (Cancel Order V2). The ticker lets Kalshi route to the right shard.
    bool cancel(std::string_view order_id, std::string_view ticker, Response& out) {
        std::string path(ORDER_PATH);
        path += '/'; path += order_id; path += "?market_ticker="; path += ticker;
        bool ok = send_request("DELETE", path, {}, true, out);
        if (!ok) reconnect();
        return ok;
    }

private:
    void connect() {
        addrinfo hints{}, *res = nullptr;
        hints.ai_family = AF_UNSPEC;
        hints.ai_socktype = SOCK_STREAM;
        if (getaddrinfo(host_, port_, &hints, &res) != 0) die("DNS lookup failed");
        for (addrinfo* a = res; a; a = a->ai_next) {
            fd_ = ::socket(a->ai_family, a->ai_socktype, a->ai_protocol);
            if (fd_ < 0) continue;
            if (::connect(fd_, a->ai_addr, a->ai_addrlen) == 0) break;
            ::close(fd_);
            fd_ = -1;
        }
        freeaddrinfo(res);
        if (fd_ < 0) die("TCP connect failed");

        int one = 1;
        setsockopt(fd_, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);  // never wait on Nagle
        setsockopt(fd_, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof one);

        ssl_ = SSL_new(ctx_);
        SSL_set_fd(ssl_, fd_);
        SSL_set_tlsext_host_name(ssl_, host_);  // SNI
        SSL_set1_host(ssl_, host_);             // certificate hostname check
        if (SSL_connect(ssl_) != 1) die("TLS handshake failed");
        last_io_ms_ = now_ms();
    }

    void disconnect() {
        if (ssl_) { SSL_shutdown(ssl_); SSL_free(ssl_); ssl_ = nullptr; }
        if (fd_ >= 0) { ::close(fd_); fd_ = -1; }
        resp_buf_.clear();
    }

    void reconnect() { disconnect(); connect(); }

    // Appends base64(Ed25519(ts + method + path)) to req_.
    void append_signature(uint64_t ts, std::string_view method, std::string_view path) {
        msg_.clear();
        msg_ += std::to_string(ts);
        msg_ += method;
        msg_ += path;
        unsigned char sig[64];
        size_t sig_len = sizeof sig;
        EVP_MD_CTX_reset(md_ctx_);
        if (EVP_DigestSignInit(md_ctx_, nullptr, nullptr, nullptr, key_) != 1 ||
            EVP_DigestSign(md_ctx_, sig, &sig_len,
                           reinterpret_cast<const unsigned char*>(msg_.data()), msg_.size()) != 1)
            die("signing failed");
        unsigned char b64[96];
        int n = EVP_EncodeBlock(b64, sig, static_cast<int>(sig_len));
        req_.append(reinterpret_cast<char*>(b64), n);
    }

    void build_body(const Order& o) {
        coid_ = "f" + std::to_string(run_id_) + "-" + std::to_string(++seq_);
        body_.clear();
        // Fields are pre-validated to be JSON-safe, so no escaping needed.
        body_ += R"({"ticker":")";   body_ += o.ticker;
        body_ += R"(","side":")";    body_ += o.side;
        body_ += R"(","price":")";   body_ += o.price;
        body_ += R"(","count":")";   body_ += o.count;
        body_ += R"(","time_in_force":")"; body_ += o.tif;
        body_ += R"(","self_trade_prevention_type":"taker_at_cross","client_order_id":")";
        body_ += coid_;
        body_ += '"';
        if (o.post_only) body_ += R"(,"post_only":true)";
        body_ += '}';
    }

    bool send_request(std::string_view method, std::string_view path, std::string_view body,
                      bool auth, Response& out) {
        using clk = std::chrono::steady_clock;
        auto us = [](clk::time_point a, clk::time_point b) {
            return std::chrono::duration<double, std::micro>(b - a).count();
        };
        tm_ = {};
        auto t0 = clk::now();
        req_.clear();
        req_ += method; req_ += ' '; req_ += path;
        req_ += " HTTP/1.1\r\nHost: "; req_ += host_;
        req_ += "\r\nConnection: keep-alive\r\n";
        if (auth) {
            uint64_t ts = now_ms();  // sign as late as possible
            req_ += "KALSHI-ACCESS-KEY: "; req_ += key_id_;
            req_ += "\r\nKALSHI-ACCESS-TIMESTAMP: "; req_ += std::to_string(ts);
            req_ += "\r\nKALSHI-ACCESS-SIGNATURE: ";
            auto ts0 = clk::now();
            append_signature(ts, method, path.substr(0, path.find('?')));  // sign without query
            tm_.sign_us = us(ts0, clk::now());
            req_ += "\r\nContent-Type: application/json\r\nContent-Length: ";
            req_ += std::to_string(body.size());
            req_ += "\r\n";
        }
        req_ += "\r\n";
        req_ += body;
        auto t1 = clk::now();
        tm_.build_us = us(t0, t1) - tm_.sign_us;

        if (SSL_write(ssl_, req_.data(), static_cast<int>(req_.size())) <= 0) return false;
        auto t2 = clk::now();
        tm_.write_us = us(t1, t2);
        bool ok = read_response(out);
        tm_.wait_us = us(t2, clk::now());  // wire + Kalshi + response parse
        last_io_ms_ = now_ms();
        return ok;
    }

    // Reads more bytes into resp_buf_. Returns false on EOF/error.
    bool fill() {
        char tmp[8192];
        int n = SSL_read(ssl_, tmp, sizeof tmp);
        if (n <= 0) return false;
        resp_buf_.append(tmp, n);
        return true;
    }

    bool read_response(Response& out) {
        size_t hdr_end;
        while ((hdr_end = resp_buf_.find("\r\n\r\n")) == std::string::npos)
            if (!fill()) return false;

        std::string_view head(resp_buf_.data(), hdr_end);
        if (head.size() < 12) return false;
        out.status = std::atoi(head.data() + 9);  // "HTTP/1.1 201 ..."

        // Lowercase copy of headers for case-insensitive lookup.
        std::string lower(head);
        for (char& c : lower) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
        bool chunked = lower.find("transfer-encoding: chunked") != std::string::npos;
        long content_len = 0;
        if (auto p = lower.find("content-length:"); p != std::string::npos)
            content_len = std::strtol(lower.c_str() + p + 15, nullptr, 10);
        if (lower.find("connection: close") != std::string::npos) close_after_ = true;

        size_t pos = hdr_end + 4;
        out.body.clear();
        if (chunked) {
            for (;;) {
                size_t eol;
                while ((eol = resp_buf_.find("\r\n", pos)) == std::string::npos)
                    if (!fill()) return false;
                long sz = std::strtol(resp_buf_.c_str() + pos, nullptr, 16);
                pos = eol + 2;
                while (resp_buf_.size() < pos + sz + 2)
                    if (!fill()) return false;
                out.body.append(resp_buf_, pos, sz);
                pos += sz + 2;
                if (sz == 0) break;
            }
        } else {
            while (resp_buf_.size() < pos + content_len)
                if (!fill()) return false;
            out.body.assign(resp_buf_, pos, content_len);
            pos += content_len;
        }
        resp_buf_.erase(0, pos);  // keep any pipelined leftovers
        if (close_after_) { close_after_ = false; reconnect(); }
        return true;
    }

    const char* host_;
    const char* port_;
    std::string key_id_;
    EVP_PKEY* key_ = nullptr;
    EVP_MD_CTX* md_ctx_ = nullptr;
    SSL_CTX* ctx_ = nullptr;
    SSL* ssl_ = nullptr;
    int fd_ = -1;
    bool close_after_ = false;
    uint64_t last_io_ms_ = 0, run_id_ = 0, seq_ = 0;
    std::string req_, body_, msg_, resp_buf_, coid_;
    Timing tm_;
};

bool json_safe(std::string_view s) {
    if (s.empty()) return false;
    for (unsigned char c : s)
        if (!(std::isalnum(c) || c == '-' || c == '_' || c == '.')) return false;
    return true;
}

const char* validate(const Order& o) {
    if (!json_safe(o.ticker)) return "bad ticker";
    if (o.side != "bid" && o.side != "ask") return "side must be bid or ask";
    if (!json_safe(o.price)) return "price must look like 0.5600";
    double p = std::strtod(std::string(o.price).c_str(), nullptr);
    if (!(p > 0.0 && p < 1.0)) return "price must be between 0 and 1";
    if (!json_safe(o.count)) return "count must look like 1.00";
    if (std::strtod(std::string(o.count).c_str(), nullptr) <= 0.0) return "count must be > 0";
    if (o.tif != "good_till_canceled" && o.tif != "immediate_or_cancel" && o.tif != "fill_or_kill")
        return "tif must be good_till_canceled | immediate_or_cancel | fill_or_kill";
    return nullptr;
}

// Pulls a string field like "order_id":"abc" out of a flat JSON response.
std::string json_str(const std::string& body, std::string_view key) {
    std::string k = "\""; k += key; k += "\":";
    auto p = body.find(k);
    if (p == std::string::npos) return {};
    p = body.find('"', p + k.size());
    if (p == std::string::npos) return {};
    auto e = body.find('"', p + 1);
    return e == std::string::npos ? std::string{} : body.substr(p + 1, e - p - 1);
}

long json_int(const std::string& body, std::string_view key) {
    std::string k = "\""; k += key; k += "\":";
    auto p = body.find(k);
    return p == std::string::npos ? 0 : std::strtol(body.c_str() + p + k.size(), nullptr, 10);
}

int run_bench(Kalshi& k, std::string_view ticker, int n) {
    constexpr int WARMUP = 5;
    constexpr auto PAIR_GAP = std::chrono::milliseconds(250);  // create+cancel = 20 tokens; Basic refills 100/s
    std::printf("i,op,warmup,http_status,sign_us,build_us,write_us,wait_us,total_us,exchange_ts_ms,local_ms\n");
    auto row = [&](int i, const char* op, const Response& r) {
        const Timing& t = k.timing();
        std::printf("%d,%s,%d,%d,%.1f,%.1f,%.1f,%.1f,%.1f,%ld,%llu\n", i, op, i < WARMUP ? 1 : 0, r.status,
                    t.sign_us, t.build_us, t.write_us, t.wait_us, t.total_us(), json_int(r.body, "ts_ms"),
                    static_cast<unsigned long long>(now_ms()));
        std::fflush(stdout);
    };
    int stuck = 0;
    for (int i = 0; i < n + WARMUP; ++i) {
        auto start = std::chrono::steady_clock::now();
        Order o{ticker, "bid", "0.0100", "1.00", "good_till_canceled", true};
        Response r;
        double rtt;
        if (!k.place(o, r, rtt)) {
            std::fprintf(stderr, "connection lost on create %d; check client_order_id %s\n", i,
                         k.last_client_order_id().c_str());
            ++stuck;
            continue;
        }
        row(i, "create", r);
        if (r.status == 429) { std::this_thread::sleep_for(std::chrono::seconds(1)); continue; }
        if (r.status != 201) {
            std::fprintf(stderr, "create %d failed: HTTP %d %s\n", i, r.status, r.body.c_str());
            if (r.status == 401 || r.status == 403) return 1;
            continue;
        }
        std::string id = json_str(r.body, "order_id");
        Response c;
        if (!k.cancel(id, ticker, c) || c.status != 200) {
            std::fprintf(stderr, "CANCEL FAILED for order %s (HTTP %d): cancel it by hand\n", id.c_str(), c.status);
            ++stuck;
        } else {
            row(i, "cancel", c);
        }
        if ((i + 1) % 25 == 0) std::fprintf(stderr, "%d/%d\n", i + 1, n + WARMUP);
        std::this_thread::sleep_until(start + PAIR_GAP);
    }
    if (stuck) std::fprintf(stderr, "%d order(s) may still be resting; check your open orders\n", stuck);
    return stuck ? 1 : 0;
}

int run_gateway(Kalshi& k) {
    std::printf("READY\n");
    std::fflush(stdout);
    std::string in;
    char buf[4096];
    for (;;) {
        pollfd p{0, POLLIN, 0};
        int r = ::poll(&p, 1, 5000);
        if (r == 0) { k.keepalive_if_idle(20000); continue; }
        if (r < 0) { if (errno == EINTR) continue; return 1; }
        ssize_t n = ::read(0, buf, sizeof buf);
        if (n <= 0) return 0;  // strategy closed stdin: exit cleanly
        in.append(buf, static_cast<size_t>(n));
        size_t nl;
        while ((nl = in.find('\n')) != std::string::npos) {
            std::string line = in.substr(0, nl);
            in.erase(0, nl + 1);
            std::istringstream ss(line);
            std::string cmd, tag, ticker, side, price, count, tif;
            ss >> cmd;
            if (cmd == "PING") { std::printf("PONG\n"); std::fflush(stdout); continue; }
            if (cmd != "ORDER") continue;
            ss >> tag >> ticker >> side >> price >> count >> tif;
            Order o{ticker, side, price, count, tif};
            if (tag.empty() || !json_safe(tag)) { std::printf("RESULT ? 0 0 REJECTED bad tag\n"); std::fflush(stdout); continue; }
            if (const char* err = validate(o)) {
                std::printf("RESULT %s 0 0 REJECTED %s\n", tag.c_str(), err);
                std::fflush(stdout);
                continue;
            }
            Response resp;
            double rtt = 0;
            if (!k.place(o, resp, rtt)) {
                std::printf("RESULT %s -1 %.3f UNKNOWN %s\n", tag.c_str(), rtt, k.last_client_order_id().c_str());
            } else {
                for (char& c : resp.body) if (c == '\n' || c == '\r') c = ' ';
                std::printf("RESULT %s %d %.3f %s\n", tag.c_str(), resp.status, rtt, resp.body.c_str());
            }
            std::fflush(stdout);
        }
    }
}

}  // namespace

int main(int argc, char** argv) {
    if (argc >= 2 && std::string_view(argv[1]) == "--gateway") {
        const char* env = std::getenv("KALSHI_ENV");
        bool prod = env && std::string_view(env) == "prod";
        const char* key_id = std::getenv("KALSHI_KEY_ID");
        const char* key_path = std::getenv("KALSHI_KEY_PATH");
        if (!key_id || !key_path) die("set KALSHI_KEY_ID and KALSHI_KEY_PATH");
        const char* host = std::getenv("KALSHI_TEST_HOST");
        const char* port = std::getenv("KALSHI_TEST_PORT");
        std::fprintf(stderr, "gateway on %s\n", prod ? "PROD" : "demo");
        Kalshi k(host ? host : (prod ? PROD_HOST : DEMO_HOST), port ? port : "443", key_id, key_path);
        k.warm();
        return run_gateway(k);
    }
    if (argc >= 2 && std::string_view(argv[1]) == "--bench") {
        if (argc < 4) { std::fprintf(stderr, "usage: %s --bench <TICKER> <N>\n", argv[0]); return 2; }
        int n = std::atoi(argv[3]);
        if (!json_safe(argv[2]) || n < 1 || n > 5000) { std::fprintf(stderr, "bad ticker or N (1-5000)\n"); return 2; }
        const char* env = std::getenv("KALSHI_ENV");
        bool prod = env && std::string_view(env) == "prod";
        const char* key_id = std::getenv("KALSHI_KEY_ID");
        const char* key_path = std::getenv("KALSHI_KEY_PATH");
        if (!key_id || !key_path) die("set KALSHI_KEY_ID and KALSHI_KEY_PATH");
        const char* host = std::getenv("KALSHI_TEST_HOST");
        const char* port = std::getenv("KALSHI_TEST_PORT");
        std::fprintf(stderr, "bench on %s: %d orders + 5 warmup, about %d s\n", prod ? "PROD" : "demo", n, (n + 5) / 4 + 1);
        Kalshi k(host ? host : (prod ? PROD_HOST : DEMO_HOST), port ? port : "443", key_id, key_path);
        k.warm();
        return run_bench(k, argv[2], n);
    }
    if (argc < 5) {
        std::fprintf(stderr, "usage: %s <TICKER> <bid|ask> <PRICE> <COUNT> [tif]\n", argv[0]);
        return 2;
    }
    Order order{argv[1], argv[2], argv[3], argv[4], argc > 5 ? argv[5] : "good_till_canceled"};
    if (const char* err = validate(order)) {
        std::fprintf(stderr, "invalid order: %s\n", err);
        return 2;
    }

    const char* env = std::getenv("KALSHI_ENV");
    bool prod = env && std::string_view(env) == "prod";
    const char* key_id = std::getenv("KALSHI_KEY_ID");
    const char* key_path = std::getenv("KALSHI_KEY_PATH");
    if (!key_id || !key_path) die("set KALSHI_KEY_ID and KALSHI_KEY_PATH");

    std::fprintf(stderr, "env: %s  warming connection...\n", prod ? "PROD" : "demo");
    // KALSHI_TEST_HOST/KALSHI_TEST_PORT: point at a local mock server for testing.
    const char* host = std::getenv("KALSHI_TEST_HOST");
    const char* port = std::getenv("KALSHI_TEST_PORT");
    Kalshi k(host ? host : (prod ? PROD_HOST : DEMO_HOST), port ? port : "443", key_id, key_path);
    k.warm();

    Response r;
    double rtt_ms = 0;
    if (!k.place(order, r, rtt_ms)) {
        std::fprintf(stderr, "connection failed mid-order; state UNKNOWN, check client_order_id %s\n",
                     k.last_client_order_id().c_str());
        return 1;
    }
    std::printf("status %d  round trip %.3f ms\n%s\n", r.status, rtt_ms, r.body.c_str());
    return 0;
}
