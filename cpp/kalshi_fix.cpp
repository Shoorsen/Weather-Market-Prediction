// Kalshi FIX order client (FIXT.1.1 / FIX50SP2, tag=value over TLS), C++17 + OpenSSL.
//
// Same two modes as kalshi_fast.cpp, so the rest of the project can use either one:
//   ./kalshi-fix --bench <TICKER> <N> > fix.csv     post-only $0.01 bids, each cancelled
//   ./kalshi-fix --gateway                          ORDER/RESULT lines on stdin/stdout
//     (an optional 7th word "post_only" makes the order post-only)
//
// What FIX changes compared with REST:
//   * You sign once, in the Logon message. Orders after that carry no signature.
//   * Messages are short tag=value lines (35=D is a new order, 54=1 is buy YES, ...).
//   * Kalshi pushes ExecutionReports back on the same connection: ack, fills, cancels.
//
// Session: KalshiNR (order entry, no retransmission), port 8228. Logon sets
// ResetSeqNumFlag=Y (required on this session), UseDollars=Y (prices like 0.5600),
// CancelOrdersOnDisconnect=Y and EnableIocCancelReport=Y (so an IOC always ends
// with a clear final report).
//
// Access: Kalshi gives FIX to Premier tier and above by default. One FIX connection
// per API key, so don't run two of these with the same key.
//
// Build:
//   g++ -O3 -march=native -flto -std=c++17 kalshi_fix.cpp -o kalshi-fix -lssl -lcrypto
//
// Env: KALSHI_KEY_ID, KALSHI_KEY_PATH (Ed25519 PEM), KALSHI_ENV=prod for production
// (default demo), KALSHI_TEST_HOST / KALSHI_TEST_PORT to point at a mock server.

#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>

#include <netdb.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cctype>
#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <map>
#include <random>
#include <sstream>
#include <string>
#include <string_view>
#include <thread>

namespace {

constexpr const char* PROD_HOST = "mm.fix.elections.kalshi.com";
constexpr const char* DEMO_HOST = "fix.demo.kalshi.co";
constexpr const char* PORT = "8228";
constexpr const char* TARGET = "KalshiNR";
constexpr int HEARTBEAT_S = 30;
constexpr char SOH = '\x01';

using clk = std::chrono::steady_clock;
double us_between(clk::time_point a, clk::time_point b) {
    return std::chrono::duration<double, std::micro>(b - a).count();
}

[[noreturn]] void die(const std::string& msg) {
    std::fprintf(stderr, "%s\n", msg.c_str());
    ERR_print_errors_fp(stderr);
    std::exit(1);
}

// FIX SendingTime: UTC, YYYYMMDD-HH:MM:SS.mmm
std::string fix_time() {
    using namespace std::chrono;
    auto now = system_clock::now();
    std::time_t t = system_clock::to_time_t(now);
    int ms = static_cast<int>(duration_cast<milliseconds>(now.time_since_epoch()).count() % 1000);
    std::tm tm{};
    gmtime_r(&t, &tm);
    char buf[32];
    std::snprintf(buf, sizeof buf, "%04d%02d%02d-%02d:%02d:%02d.%03d", tm.tm_year + 1900, tm.tm_mon + 1,
                  tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec, ms);
    return buf;
}

std::string uuid4() {
    static std::mt19937_64 rng{std::random_device{}()};
    unsigned char b[16];
    for (int i = 0; i < 16; i += 8) {
        uint64_t r = rng();
        std::memcpy(b + i, &r, 8);
    }
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    char s[37];
    std::snprintf(s, sizeof s, "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x", b[0], b[1],
                  b[2], b[3], b[4], b[5], b[6], b[7], b[8], b[9], b[10], b[11], b[12], b[13], b[14], b[15]);
    return s;
}

// A parsed FIX message: tag -> value (last one wins; we don't need repeating groups).
using Msg = std::map<int, std::string>;

std::string get(const Msg& m, int tag) {
    auto it = m.find(tag);
    return it == m.end() ? std::string{} : it->second;
}

struct Order {
    std::string ticker, side, price, count, tif;  // side: bid = buy YES, ask = sell YES (buy NO)
    bool post_only = false;
};

struct Outcome {
    bool ok = false;            // false: connection problem, state unknown
    bool rejected = false;
    std::string order_id, status, text, filled = "0", avg_px;
    double ack_us = 0;          // write -> first ExecutionReport
    double done_us = 0;         // write -> final ExecutionReport
    double build_us = 0, write_us = 0;
};

class FixSession {
public:
    FixSession(const char* host, const char* port, std::string key_id, const char* key_path)
        : host_(host), port_(port), sender_(std::move(key_id)) {
        FILE* f = std::fopen(key_path, "r");
        if (!f) die("cannot open key file");
        key_ = PEM_read_PrivateKey(f, nullptr, nullptr, nullptr);
        std::fclose(f);
        if (!key_ || EVP_PKEY_get_id(key_) != EVP_PKEY_ED25519) die("expected an Ed25519 private key");
        ctx_ = SSL_CTX_new(TLS_client_method());
        SSL_CTX_set_min_proto_version(ctx_, TLS1_2_VERSION);
        SSL_CTX_set_default_verify_paths(ctx_);
        SSL_CTX_set_verify(ctx_, SSL_VERIFY_PEER, nullptr);
        out_.reserve(1024);
        in_.reserve(16384);
    }
    ~FixSession() {
        if (ssl_) { SSL_shutdown(ssl_); SSL_free(ssl_); }
        if (fd_ >= 0) ::close(fd_);
        SSL_CTX_free(ctx_);
        EVP_PKEY_free(key_);
    }

    int fd() const { return fd_; }
    bool buffered() const { return ssl_ && (SSL_pending(ssl_) > 0 || has_full_message()); }

    // TCP + TLS, then a signed Logon. Returns false (with a reason on stderr) if rejected.
    bool logon() {
        connect_tls();
        seq_out_ = 1;
        std::string t = fix_time();
        // Kalshi signs SendingTime, MsgType, MsgSeqNum, SenderCompID, TargetCompID joined by SOH.
        std::string pre = t + SOH + "A" + SOH + "1" + SOH + sender_ + SOH + TARGET;
        std::string sig = sign_b64(pre);
        std::string body;
        field(body, 98, "0");
        field(body, 108, std::to_string(HEARTBEAT_S));
        field(body, 95, std::to_string(sig.size()));
        field(body, 96, sig);
        field(body, 141, "Y");
        field(body, 1137, "9");
        field(body, 8013, "Y");
        field(body, 21005, "Y");
        field(body, 21007, "Y");
        if (!send("A", body, t)) return false;
        for (;;) {
            Msg m;
            if (!read_msg(m, 10000)) { std::fprintf(stderr, "no Logon reply\n"); return false; }
            std::string type = get(m, 35);
            if (type == "A") return true;
            if (type == "5" || type == "3") {
                std::fprintf(stderr, "Logon refused: %s\n", get(m, 58).c_str());
                return false;
            }
            handle_admin(m);
        }
    }

    void logout() {
        std::string body;
        field(body, 58, "bye");
        send("5", body);
    }

    // Sends a NewOrderSingle and waits until the order is settled enough to report:
    // final state for IOC/FOK, the acknowledgement (or reject) for resting orders.
    Outcome place(const Order& o, std::string& clordid_out) {
        Outcome r;
        auto t0 = clk::now();
        std::string id = uuid4();
        clordid_out = id;
        std::string body;
        field(body, 11, id);
        if (o.post_only) field(body, 18, "6");
        field(body, 38, qty(o.count));
        field(body, 40, "2");
        field(body, 44, o.price);
        field(body, 54, o.side == "bid" ? "1" : "2");
        field(body, 55, o.ticker);
        field(body, 59, tif(o.tif));
        field(body, 2964, "1");
        auto t1 = clk::now();
        r.build_us = us_between(t0, t1);
        if (!send("D", body)) return r;
        auto t2 = clk::now();
        r.write_us = us_between(t1, t2);
        bool resting = o.tif == "good_till_canceled";
        return await(id, t2, resting, r);
    }

    Outcome cancel(const std::string& orig_id, const Order& o) {
        Outcome r;
        auto t0 = clk::now();
        std::string id = uuid4();
        std::string body;
        field(body, 11, id);
        field(body, 41, orig_id);
        field(body, 54, o.side == "bid" ? "1" : "2");
        field(body, 55, o.ticker);
        auto t1 = clk::now();
        r.build_us = us_between(t0, t1);
        if (!send("F", body)) return r;
        auto t2 = clk::now();
        r.write_us = us_between(t1, t2);
        return await(id, t2, false, r);
    }

    // Answer heartbeats/test requests and keep our side of the heartbeat going.
    // readable: the socket has bytes waiting (from poll). Returns false if the session dropped.
    bool service(bool readable) {
        Msg m;
        if (readable || buffered()) {
            if (!read_msg(m, 50)) return !readable;   // readable but nothing parsed: peer closed
            log_unsolicited(m);
            while (buffered() && read_msg(m, 0)) log_unsolicited(m);
        }
        if (std::chrono::duration<double>(clk::now() - last_sent_).count() >= HEARTBEAT_S - 1) send("0", "");
        return true;
    }

private:
    static void field(std::string& s, int tag, std::string_view v) {
        s += std::to_string(tag);
        s += '=';
        s += v;
        s += SOH;
    }
    static std::string qty(const std::string& c) {
        auto p = c.find('.');
        if (p != std::string::npos && c.find_first_not_of('0', p + 1) == std::string::npos) return c.substr(0, p);
        return c;
    }
    static const char* tif(const std::string& t) {
        if (t == "immediate_or_cancel") return "3";
        if (t == "fill_or_kill") return "4";
        return "1";
    }

    Outcome await(const std::string& id, clk::time_point sent, bool resting, Outcome& r) {
        for (;;) {
            Msg m;
            if (!read_msg(m, 10000)) return r;  // r.ok stays false: state unknown
            std::string type = get(m, 35);
            if (type == "8" && get(m, 11) == id) {
                double us = us_between(sent, clk::now());
                if (r.ack_us == 0) r.ack_us = us;
                r.order_id = get(m, 37);
                std::string st = get(m, 39), ex = get(m, 150);
                if (!get(m, 14).empty()) r.filled = get(m, 14);
                if (!get(m, 6).empty()) r.avg_px = get(m, 6);
                r.text = get(m, 58);
                bool final = st == "2" || st == "4" || st == "8" || st == "C";
                if (final || (resting && (ex == "0" || st == "1"))) {
                    r.done_us = us;
                    r.ok = true;
                    r.rejected = st == "8";
                    r.status = st == "2" ? "filled" : st == "4" ? "canceled" : st == "8" ? "rejected"
                             : st == "C" ? "expired" : st == "1" ? "partially_filled" : "resting";
                    return r;
                }
            } else if (type == "9" && get(m, 11) == id) {  // cancel rejected
                r.ok = true;
                r.rejected = true;
                r.status = "cancel_rejected";
                r.text = get(m, 58);
                r.ack_us = r.done_us = us_between(sent, clk::now());
                return r;
            } else if (type == "3" || type == "j") {  // session or business reject
                r.ok = true;
                r.rejected = true;
                r.status = "rejected";
                r.text = get(m, 58);
                r.ack_us = r.done_us = us_between(sent, clk::now());
                return r;
            } else if (type == "5") {
                std::fprintf(stderr, "Kalshi logged out: %s\n", get(m, 58).c_str());
                return r;
            } else {
                handle_admin(m);
            }
        }
    }

    void log_unsolicited(const Msg& m) {
        std::string type = get(m, 35);
        if (type == "5") std::fprintf(stderr, "Kalshi logged out: %s\n", get(m, 58).c_str());
        else if (type == "8") std::fprintf(stderr, "execution report for %s: status %s\n", get(m, 11).c_str(), get(m, 39).c_str());
        handle_admin(m);
    }

    void handle_admin(const Msg& m) {
        std::string type = get(m, 35);
        if (type == "1") {  // TestRequest: reply with a Heartbeat that echoes TestReqID
            std::string body;
            field(body, 112, get(m, 112));
            send("0", body);
        }
    }

    void connect_tls() {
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
        setsockopt(fd_, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
        ssl_ = SSL_new(ctx_);
        SSL_set_fd(ssl_, fd_);
        SSL_set_tlsext_host_name(ssl_, host_);
        SSL_set1_host(ssl_, host_);
        if (SSL_connect(ssl_) != 1) die("TLS handshake failed");
    }

    std::string sign_b64(const std::string& msg) {
        EVP_MD_CTX* c = EVP_MD_CTX_new();
        unsigned char sig[64];
        size_t n = sizeof sig;
        if (EVP_DigestSignInit(c, nullptr, nullptr, nullptr, key_) != 1 ||
            EVP_DigestSign(c, sig, &n, reinterpret_cast<const unsigned char*>(msg.data()), msg.size()) != 1)
            die("signing failed");
        EVP_MD_CTX_free(c);
        unsigned char b64[96];
        int len = EVP_EncodeBlock(b64, sig, static_cast<int>(n));
        return std::string(reinterpret_cast<char*>(b64), len);
    }

    // Header + body + checksum, one SSL_write.
    bool send(const char* type, const std::string& body, std::string t = {}) {
        if (t.empty()) t = fix_time();
        std::string inner;
        field(inner, 35, type);
        field(inner, 49, sender_);
        field(inner, 56, TARGET);
        field(inner, 34, std::to_string(seq_out_++));
        field(inner, 52, t);
        inner += body;
        out_.clear();
        field(out_, 8, "FIXT.1.1");
        field(out_, 9, std::to_string(inner.size()));
        out_ += inner;
        unsigned sum = 0;
        for (unsigned char ch : out_) sum += ch;
        char cs[8];
        std::snprintf(cs, sizeof cs, "%03u", sum % 256);
        field(out_, 10, cs);
        if (SSL_write(ssl_, out_.data(), static_cast<int>(out_.size())) <= 0) return false;
        last_sent_ = clk::now();
        return true;
    }

    bool has_full_message() const {
        auto p = in_.find(std::string("10=") );
        while (p != std::string::npos) {
            if ((p == 0 || in_[p - 1] == SOH) && p + 7 <= in_.size() && in_[p + 6] == SOH) return true;
            p = in_.find("10=", p + 1);
        }
        return false;
    }

    // Reads one complete message (uses BodyLength to find its end). Heartbeats are kept
    // going while we wait.
    bool read_msg(Msg& m, int timeout_ms) {
        auto deadline = clk::now() + std::chrono::milliseconds(timeout_ms);
        for (;;) {
            if (extract(m)) return true;
            if (SSL_pending(ssl_) == 0) {
                int left = static_cast<int>(std::chrono::duration_cast<std::chrono::milliseconds>(deadline - clk::now()).count());
                if (left <= 0) return false;
                pollfd p{fd_, POLLIN, 0};
                int r = ::poll(&p, 1, std::min(left, 1000));
                if (r < 0 && errno != EINTR) return false;
                if (std::chrono::duration<double>(clk::now() - last_sent_).count() >= HEARTBEAT_S - 1) send("0", "");
                if (r <= 0) continue;
            }
            char buf[8192];
            int n = SSL_read(ssl_, buf, sizeof buf);
            if (n <= 0) return false;
            in_.append(buf, n);
        }
    }

    bool extract(Msg& m) {
        if (in_.size() < 20) return false;
        auto b = in_.find("9=");
        if (in_.compare(0, 2, "8=") != 0 || b == std::string::npos) return false;
        auto e = in_.find(SOH, b);
        if (e == std::string::npos) return false;
        size_t body_len = std::strtoul(in_.c_str() + b + 2, nullptr, 10);
        size_t total = e + 1 + body_len + 7;  // body, then "10=xxx<SOH>"
        if (in_.size() < total) return false;
        std::string msg = in_.substr(0, total);
        in_.erase(0, total);
        unsigned sum = 0;
        for (size_t i = 0; i < total - 7; ++i) sum += static_cast<unsigned char>(msg[i]);
        if (std::atoi(msg.c_str() + total - 4) != static_cast<int>(sum % 256))
            std::fprintf(stderr, "warning: bad checksum on incoming message\n");
        m.clear();
        size_t i = 0;
        while (i < msg.size()) {
            auto eq = msg.find('=', i), end = msg.find(SOH, i);
            if (eq == std::string::npos || end == std::string::npos) break;
            m[std::atoi(msg.c_str() + i)] = msg.substr(eq + 1, end - eq - 1);
            i = end + 1;
        }
        return true;
    }

    const char* host_;
    const char* port_;
    std::string sender_;
    EVP_PKEY* key_ = nullptr;
    SSL_CTX* ctx_ = nullptr;
    SSL* ssl_ = nullptr;
    int fd_ = -1;
    int seq_out_ = 1;
    clk::time_point last_sent_ = clk::now();
    std::string out_, in_;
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
    double p = std::strtod(o.price.c_str(), nullptr);
    if (!json_safe(o.price) || !(p > 0.0 && p < 1.0)) return "price must be between 0 and 1";
    if (!json_safe(o.count) || std::strtod(o.count.c_str(), nullptr) <= 0.0) return "count must be > 0";
    if (o.tif != "good_till_canceled" && o.tif != "immediate_or_cancel" && o.tif != "fill_or_kill")
        return "tif must be good_till_canceled | immediate_or_cancel | fill_or_kill";
    return nullptr;
}

std::string result_json(const Outcome& r, const std::string& clordid) {
    std::string fill = r.filled.find('.') == std::string::npos ? r.filled + ".00" : r.filled;
    std::string s = "{\"order_id\":\"" + r.order_id + "\",\"client_order_id\":\"" + clordid +
                    "\",\"status\":\"" + r.status + "\",\"fill_count\":\"" + fill + "\"";
    if (!r.avg_px.empty()) s += ",\"average_fill_price\":\"" + r.avg_px + "\"";
    if (!r.text.empty()) {
        std::string t;
        for (char c : r.text) if (c != '"' && c != '\\' && c != '\n') t += c;
        s += ",\"text\":\"" + t + "\"";
    }
    s += ",\"ack_ms\":" + std::to_string(r.ack_us / 1000) + "}";
    return s;
}

int run_gateway(FixSession& s) {
    std::printf("READY\n");
    std::fflush(stdout);
    std::string in;
    char buf[4096];
    for (;;) {
        pollfd p[2] = {{0, POLLIN, 0}, {s.fd(), POLLIN, 0}};
        int r = s.buffered() ? 0 : ::poll(p, 2, 1000);
        if (r < 0 && errno != EINTR) return 1;
        if (!s.service(r > 0 && (p[1].revents & (POLLIN | POLLHUP)))) {
            std::fprintf(stderr, "FIX session closed\n");
            return 1;
        }
        if (r <= 0 || !(p[0].revents & (POLLIN | POLLHUP))) continue;
        ssize_t n = ::read(0, buf, sizeof buf);
        if (n <= 0) { s.logout(); return 0; }
        in.append(buf, static_cast<size_t>(n));
        size_t nl;
        while ((nl = in.find('\n')) != std::string::npos) {
            std::istringstream ss(in.substr(0, nl));
            in.erase(0, nl + 1);
            std::string cmd, tag;
            Order o;
            ss >> cmd;
            if (cmd == "PING") { std::printf("PONG\n"); std::fflush(stdout); continue; }
            if (cmd != "ORDER") continue;
            std::string flag;
            ss >> tag >> o.ticker >> o.side >> o.price >> o.count >> o.tif >> flag;
            o.post_only = flag == "post_only";
            if (!json_safe(tag)) { std::printf("RESULT ? 0 0 REJECTED bad tag\n"); std::fflush(stdout); continue; }
            if (const char* err = validate(o)) {
                std::printf("RESULT %s 0 0 REJECTED %s\n", tag.c_str(), err);
                std::fflush(stdout);
                continue;
            }
            std::string id;
            Outcome res = s.place(o, id);
            double ms = res.done_us / 1000;
            if (!res.ok) {
                std::printf("RESULT %s -1 %.3f UNKNOWN %s\n", tag.c_str(), ms, id.c_str());
                std::fflush(stdout);
                return 1;  // the session is no longer trustworthy; let the caller decide
            }
            std::printf("RESULT %s %d %.3f %s\n", tag.c_str(), res.rejected ? 400 : 201, ms, result_json(res, id).c_str());
            std::fflush(stdout);
        }
    }
}

int run_bench(FixSession& s, const std::string& ticker, int n) {
    constexpr int WARMUP = 5;
    std::printf("i,op,warmup,http_status,sign_us,build_us,write_us,wait_us,total_us,exchange_ts_ms,local_ms\n");
    auto row = [&](int i, const char* op, const Outcome& r) {
        double total = r.build_us + r.write_us + r.done_us;
        auto now_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                          std::chrono::system_clock::now().time_since_epoch()).count();
        // Status uses the REST codes so build_data.py can read both files the same way.
        int code = r.rejected ? 400 : (std::string(op) == "create" ? 201 : 200);
        std::printf("%d,%s,%d,%d,0.0,%.1f,%.1f,%.1f,%.1f,0,%lld\n", i, op, i < WARMUP ? 1 : 0, code, r.build_us,
                    r.write_us, r.done_us, total, static_cast<long long>(now_ms));
        std::fflush(stdout);
    };
    int stuck = 0;
    for (int i = 0; i < n + WARMUP; ++i) {
        auto start = clk::now();
        Order o{ticker, "bid", "0.0100", "1", "good_till_canceled", true};
        std::string id;
        Outcome c = s.place(o, id);
        if (!c.ok) { std::fprintf(stderr, "lost connection on create %d (ClOrdID %s)\n", i, id.c_str()); return 1; }
        row(i, "create", c);
        if (c.rejected) {
            std::fprintf(stderr, "create %d rejected: %s\n", i, c.text.c_str());
            std::this_thread::sleep_for(std::chrono::seconds(1));
            continue;
        }
        Outcome x = s.cancel(id, o);
        if (!x.ok || x.rejected) {
            std::fprintf(stderr, "CANCEL FAILED for ClOrdID %s: %s (cancel it by hand)\n", id.c_str(), x.text.c_str());
            ++stuck;
        } else {
            row(i, "cancel", x);
        }
        if ((i + 1) % 25 == 0) std::fprintf(stderr, "%d/%d\n", i + 1, n + WARMUP);
        std::this_thread::sleep_until(start + std::chrono::milliseconds(250));
    }
    s.logout();
    if (stuck) std::fprintf(stderr, "%d order(s) may still be resting; check your open orders\n", stuck);
    return stuck ? 1 : 0;
}

}  // namespace

int main(int argc, char** argv) {
    bool bench = argc >= 4 && std::string_view(argv[1]) == "--bench";
    bool gateway = argc >= 2 && std::string_view(argv[1]) == "--gateway";
    if (!bench && !gateway) {
        std::fprintf(stderr, "usage: %s --bench <TICKER> <N> > fix.csv\n       %s --gateway\n", argv[0], argv[0]);
        return 2;
    }
    const char* env = std::getenv("KALSHI_ENV");
    bool prod = env && std::string_view(env) == "prod";
    const char* key_id = std::getenv("KALSHI_KEY_ID");
    const char* key_path = std::getenv("KALSHI_KEY_PATH");
    if (!key_id || !key_path) die("set KALSHI_KEY_ID and KALSHI_KEY_PATH");
    const char* host = std::getenv("KALSHI_TEST_HOST");
    const char* port = std::getenv("KALSHI_TEST_PORT");
    FixSession s(host ? host : (prod ? PROD_HOST : DEMO_HOST), port ? port : PORT, key_id, key_path);
    std::fprintf(stderr, "FIX %s on %s\n", bench ? "bench" : "gateway", prod ? "PROD" : "demo");
    if (!s.logon()) return 1;
    if (bench) {
        int n = std::atoi(argv[3]);
        if (!json_safe(argv[2]) || n < 1 || n > 5000) die("bad ticker or N (1-5000)");
        return run_bench(s, argv[2], n);
    }
    return run_gateway(s);
}
