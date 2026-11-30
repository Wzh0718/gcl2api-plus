package main

import (
	"context"
	"crypto/tls"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const maxRequestBody = 256 << 20

// Transport profiles. CloudCode carries a protocol version per profile so the
// upstream sees the same HTTP version the claimed client binary would use:
// the official 2.31.0 client negotiates HTTP/2 for CloudCode, older builds did
// not. Advertising "antigravity/hub/2.35.2" while speaking HTTP/1.1 is a
// transport-level inconsistency that a UA alone cannot explain away, so the
// Python side picks the profile from the account's own device profile.
const (
	profileOAuth           = "oauth"
	profileTelemetry       = "telemetry"
	profileCloudCodeHTTP1  = "cloudcode-h1"
	profileCloudCodeHTTP2  = "cloudcode-h2"
	profileCloudCodeLegacy = "cloudcode" // pre-versioning callers: keep HTTP/1.1
)

// isCloudCodeProfile reports whether profile addresses the CloudCode API
// (the only family that carries the account's own User-Agent).
func isCloudCodeProfile(profile string) bool {
	switch profile {
	case profileCloudCodeHTTP1, profileCloudCodeHTTP2, profileCloudCodeLegacy:
		return true
	}
	return false
}

// profileIsValid rejects unknown profiles before a transport is built; a
// typo must not silently fall back to a different protocol version.
func profileIsValid(profile string) bool {
	if isCloudCodeProfile(profile) {
		return true
	}
	return profile == profileOAuth || profile == profileTelemetry
}

// profileUsesHTTP2 reports whether this profile must negotiate HTTP/2.
// OAuth and telemetry keep Go's default negotiation (they do not carry the
// account User-Agent); CloudCode follows the claimed hub build.
func profileUsesHTTP2(profile string) bool {
	return profile == profileOAuth || profile == profileTelemetry || profile == profileCloudCodeHTTP2
}

// profileUsesDefaultUserAgent reports whether the relay must drop the caller
// User-Agent so Go's own value is sent.
func profileUsesDefaultUserAgent(profile string) bool {
	return profile == profileOAuth || profile == profileTelemetry
}

// relayFailureHeader marks a 502 this relay synthesized itself. The upstream
// returned nothing at all, so the status must not be read as an upstream 5xx:
// callers use it to keep a transport hiccup off the account's cooldown.
const relayFailureHeader = "X-Agy-Relay-Failure"

// maxFailureReasonBytes bounds the diagnostic suffix so a pathological error
// string cannot become a large response body or log line.
const maxFailureReasonBytes = 300

// compactFailureReason renders a single-line, bounded copy of err. A
// *url.Error wrapper is unwrapped so the transport cause survives instead of
// being buried behind a repeated method and URL.
func compactFailureReason(err error) string {
	var urlErr *url.Error
	if errors.As(err, &urlErr) && urlErr.Err != nil {
		err = urlErr.Err
	}
	text := strings.Join(strings.Fields(err.Error()), " ")
	if len(text) > maxFailureReasonBytes {
		text = text[:maxFailureReasonBytes] + "..."
	}
	return text
}

func isProxyLayerFailure(text string) bool {
	lower := strings.ToLower(text)
	return strings.Contains(lower, "proxyconnect") ||
		strings.Contains(lower, "proxy connect") ||
		strings.Contains(lower, "socks")
}

func isTimeoutFailure(err error) bool {
	if errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	var netErr net.Error
	return errors.As(err, &netErr) && netErr.Timeout()
}

// failureTag classifies a transport-level failure into a stable short tag.
// "proxy-*" means the proxy hop itself failed; the caller may then hold that
// node against the account. Every other tag is origin-side or client-side.
func failureTag(err error) string {
	text := compactFailureReason(err)
	if errors.Is(err, context.Canceled) {
		return "client-canceled"
	}
	proxyLayer := isProxyLayerFailure(text)
	switch {
	case isTimeoutFailure(err) && proxyLayer:
		return "proxy-timeout"
	case isTimeoutFailure(err):
		return "upstream-timeout"
	case proxyLayer:
		return "proxy-connect"
	}
	return "transport-error"
}

// failureReason renders the tag plus the transport cause for the body and log.
func failureReason(err error, timeout time.Duration) string {
	tag := failureTag(err)
	if tag == "client-canceled" {
		return tag
	}
	detail := compactFailureReason(err)
	if isTimeoutFailure(err) {
		return fmt.Sprintf("%s after %dms: %s", tag, timeout.Milliseconds(), detail)
	}
	return tag + ": " + detail
}

type transportEntry struct {
	transport *http.Transport
	lastUsed  time.Time
}

type transportPool struct {
	mu         sync.Mutex
	entries    map[string]*transportEntry
	maxEntries int
}

func newTransportPool() *transportPool {
	return &transportPool{entries: make(map[string]*transportEntry), maxEntries: 128}
}

func proxyFunc(raw string) (func(*http.Request) (*url.URL, error), error) {
	if raw == "" {
		return nil, nil
	}
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Host == "" {
		return nil, fmt.Errorf("invalid proxy")
	}
	switch parsed.Scheme {
	case "http", "https", "socks5":
	case "socks5h":
		parsed.Scheme = "socks5"
	default:
		return nil, fmt.Errorf("unsupported proxy")
	}
	return http.ProxyURL(parsed), nil
}

func (p *transportPool) transport(profile, proxyURL string) (*http.Transport, error) {
	if !profileIsValid(profile) {
		return nil, fmt.Errorf("invalid profile")
	}
	proxy, err := proxyFunc(proxyURL)
	if err != nil {
		return nil, err
	}
	key := profile + "\x00" + proxyURL
	now := time.Now()
	p.evictIdle(now)
	p.mu.Lock()
	defer p.mu.Unlock()
	if entry := p.entries[key]; entry != nil {
		entry.lastUsed = now
		return entry.transport, nil
	}
	if len(p.entries) >= p.maxEntries {
		p.evictOldestLocked()
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = proxy
	if profileUsesHTTP2(profile) {
		transport.ForceAttemptHTTP2 = true
	} else {
		transport.ForceAttemptHTTP2 = false
		transport.TLSClientConfig = &tls.Config{}
		transport.TLSNextProto = make(map[string]func(string, *tls.Conn) http.RoundTripper)
	}
	p.entries[key] = &transportEntry{transport: transport, lastUsed: now}
	return transport, nil
}

func (p *transportPool) evictOldestLocked() {
	var oldestKey string
	var oldest time.Time
	for key, entry := range p.entries {
		if oldestKey == "" || entry.lastUsed.Before(oldest) {
			oldestKey, oldest = key, entry.lastUsed
		}
	}
	if oldestKey != "" {
		p.entries[oldestKey].transport.CloseIdleConnections()
		delete(p.entries, oldestKey)
	}
}

func (p *transportPool) evictIdle(now time.Time) {
	p.mu.Lock()
	defer p.mu.Unlock()
	for key, entry := range p.entries {
		if now.Sub(entry.lastUsed) > 15*time.Minute {
			entry.transport.CloseIdleConnections()
			delete(p.entries, key)
		}
	}
	for len(p.entries) > p.maxEntries {
		p.evictOldestLocked()
	}
}

type server struct {
	allowedHosts map[string]bool
	allowHTTP    bool
	pool         *transportPool
}

var hopHeaders = map[string]bool{
	"Connection":          true,
	"Proxy-Connection":    true,
	"Keep-Alive":          true,
	"Proxy-Authenticate":  true,
	"Proxy-Authorization": true,
	"Te":                  true,
	"Trailer":             true,
	"Transfer-Encoding":   true,
	"Upgrade":             true,
}

func (s *server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/request" {
		http.NotFound(w, r)
		return
	}
	target, err := url.Parse(r.Header.Get("X-Agy-Target-Url"))
	if err != nil || target.Hostname() == "" || !s.allowedHosts[target.Hostname()] {
		http.Error(w, "target host is not allowed", http.StatusForbidden)
		return
	}
	if target.Scheme != "https" && !(s.allowHTTP && target.Scheme == "http") {
		http.Error(w, "target scheme is not allowed", http.StatusForbidden)
		return
	}
	profile := r.Header.Get("X-Agy-Profile")
	transport, err := s.pool.transport(profile, r.Header.Get("X-Agy-Proxy-Url"))
	if err != nil {
		http.Error(w, "invalid transport configuration", http.StatusBadRequest)
		return
	}
	timeoutMS, _ := strconv.Atoi(r.Header.Get("X-Agy-Timeout-Ms"))
	if timeoutMS <= 0 {
		timeoutMS = 30000
	}
	timeout := time.Duration(timeoutMS) * time.Millisecond
	if r.Header.Get("X-Agy-Streaming") == "1" {
		timeout = 0
	}

	var body io.ReadCloser = http.NoBody
	if r.Body != nil {
		body = http.MaxBytesReader(w, r.Body, maxRequestBody)
	}
	upstream, err := http.NewRequestWithContext(r.Context(), r.Method, target.String(), body)
	if err != nil {
		http.Error(w, "invalid upstream request", http.StatusBadRequest)
		return
	}
	upstream.ContentLength = r.ContentLength
	for name, values := range r.Header {
		if strings.HasPrefix(name, "X-Agy-") || hopHeaders[name] {
			continue
		}
		for _, value := range values {
			upstream.Header.Add(name, value)
		}
	}
	upstream.Header.Del("Accept")
	upstream.Header.Del("Accept-Encoding")
	upstream.Header.Del("Content-Length")
	if profileUsesDefaultUserAgent(profile) {
		upstream.Header.Del("User-Agent")
	}

	client := &http.Client{
		Transport: transport,
		Timeout:   timeout,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	response, err := client.Do(upstream)
	if err != nil {
		reason := failureReason(err, timeout)
		// The Python caller forwards stderr into its log stream, so the raw
		// cause survives even when the client never reads this body.
		fmt.Fprintf(os.Stderr, "[agytransport] %s %s failed: %s\n", r.Method, target.Redacted(), reason)
		w.Header().Set(relayFailureHeader, failureTag(err))
		http.Error(w, "upstream request failed: "+reason, http.StatusBadGateway)
		return
	}
	defer response.Body.Close()
	for name, values := range response.Header {
		if hopHeaders[name] {
			continue
		}
		for _, value := range values {
			w.Header().Add(name, value)
		}
	}
	w.WriteHeader(response.StatusCode)
	flusher, _ := w.(http.Flusher)
	if flusher != nil && response.StatusCode != http.StatusOK {
		flusher.Flush()
	}
	buffer := make([]byte, 32*1024)
	for {
		read, readErr := response.Body.Read(buffer)
		if read > 0 {
			if _, writeErr := w.Write(buffer[:read]); writeErr != nil {
				return
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
		if readErr == io.EOF {
			return
		}
		if readErr != nil {
			return
		}
	}
}

func main() {
	socketPath := flag.String("socket", "", "Unix socket path")
	allowed := flag.String("allowed-hosts", "play.googleapis.com,oauth2.googleapis.com,www.googleapis.com,daily-cloudcode-pa.googleapis.com,cloudcode-pa.googleapis.com,generativelanguage.googleapis.com", "comma-separated target hosts")
	allowHTTP := flag.Bool("allow-http", false, "allow plaintext upstream URLs for local tests")
	flag.Parse()
	if *socketPath == "" {
		return
	}
	allowedHosts := make(map[string]bool)
	for _, host := range strings.Split(*allowed, ",") {
		if host = strings.TrimSpace(host); host != "" {
			allowedHosts[host] = true
		}
	}
	_ = os.Remove(*socketPath)
	listener, err := net.Listen("unix", *socketPath)
	if err != nil {
		return
	}
	defer listener.Close()
	if err := os.Chmod(*socketPath, 0o600); err != nil {
		return
	}
	application := &http.Server{
		Handler:           &server{allowedHosts: allowedHosts, allowHTTP: *allowHTTP, pool: newTransportPool()},
		ReadHeaderTimeout: 30 * time.Second,
	}
	stopped := make(chan os.Signal, 1)
	signal.Notify(stopped, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		<-stopped
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = application.Shutdown(ctx)
	}()
	_ = application.Serve(listener)
}
