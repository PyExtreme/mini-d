package main

import (
	"context"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"sort"
	"sync"
	"time"
)

// settle is how long a picked request may take to show up in the pod's
// metrics. A scrape only clears picks older than this.
const settle = 20 * time.Millisecond

// Pool keeps the list of model server pods and their latest metrics.
// Pods are found by resolving a headless Service: its DNS name returns one
// address per Ready pod.
type Pool struct {
	host     string // headless Service name, e.g. sim-pool
	port     string // model server port, e.g. 8000
	interval time.Duration
	client   *http.Client

	countInFlight bool
	pickMu        sync.Mutex // makes choosing a pod and recording the pick one step

	mu  sync.RWMutex
	eps map[string]*endpoint
}

type endpoint struct {
	addr   string
	cancel context.CancelFunc

	mu    sync.Mutex
	m     Metrics
	at    time.Time
	err   error
	picks uint64
	sent  []time.Time // picks no scrape has caught up with yet, oldest first

	prefixes *prefixIndex // guarded by Pool.pickMu
}

// observe stores the result of a scrape that began at start.
func (ep *endpoint) observe(m Metrics, err error, start time.Time) {
	ep.mu.Lock()
	defer ep.mu.Unlock()
	ep.err = err
	if err != nil {
		return
	}
	ep.m, ep.at = m, time.Now()
	i := 0
	for i < len(ep.sent) && start.Sub(ep.sent[i]) >= settle {
		i++
	}
	ep.sent = ep.sent[i:]
}

func NewPool(host, port string, interval time.Duration) *Pool {
	return &Pool{
		host:     host,
		port:     port,
		interval: interval,
		client:   &http.Client{Timeout: interval},
		eps:      map[string]*endpoint{},

		countInFlight: true,
	}
}

// Run re-resolves the Service every refresh and starts or stops one poller
// per pod.
func (p *Pool) Run(ctx context.Context, refresh time.Duration) {
	t := time.NewTicker(refresh)
	defer t.Stop()
	for {
		p.resolve(ctx)
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

func (p *Pool) resolve(ctx context.Context) {
	ips, err := net.DefaultResolver.LookupHost(ctx, p.host)
	if err != nil {
		log.Printf("resolve %s: %v", p.host, err)
		ips = nil
	}
	want := map[string]bool{}
	for _, ip := range ips {
		want[net.JoinHostPort(ip, p.port)] = true
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	for addr, ep := range p.eps {
		if !want[addr] {
			ep.cancel()
			delete(p.eps, addr)
			log.Printf("endpoint removed: %s", addr)
		}
	}
	for addr := range want {
		if _, ok := p.eps[addr]; ok {
			continue
		}
		epCtx, cancel := context.WithCancel(ctx)
		ep := &endpoint{addr: addr, cancel: cancel, prefixes: newPrefixIndex(indexBlocks)}
		p.eps[addr] = ep
		go p.poll(epCtx, ep)
		log.Printf("endpoint added: %s", addr)
	}
}

func (p *Pool) poll(ctx context.Context, ep *endpoint) {
	t := time.NewTicker(p.interval)
	defer t.Stop()
	for {
		start := time.Now()
		m, err := p.scrape(ctx, ep.addr)
		ep.observe(m, err, start)
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

func (p *Pool) scrape(ctx context.Context, addr string) (Metrics, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+addr+"/metrics", nil)
	if err != nil {
		return Metrics{}, err
	}
	resp, err := p.client.Do(req)
	if err != nil {
		return Metrics{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return Metrics{}, fmt.Errorf("GET /metrics: %s", resp.Status)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return Metrics{}, err
	}
	return parseMetrics(body)
}

// Candidates returns the pods whose metrics are newer than maxAge. A pod we
// can't scrape is left out rather than scored on old numbers.
func (p *Pool) Candidates(maxAge time.Duration) []Candidate {
	p.mu.RLock()
	defer p.mu.RUnlock()
	now := time.Now()
	out := make([]Candidate, 0, len(p.eps))
	for _, ep := range p.eps {
		ep.mu.Lock()
		if !ep.at.IsZero() && now.Sub(ep.at) <= maxAge {
			out = append(out, Candidate{Addr: ep.addr, M: ep.m, InFlight: len(ep.sent)})
		}
		ep.mu.Unlock()
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Addr < out[j].Addr })
	return out
}

// Pick chooses a pod for a prompt and records the request against it.
func (p *Pool) Pick(maxAge time.Duration, w Weights, blocks []uint64, tieBreak func(n int) int) (string, []Candidate, []float64) {
	p.pickMu.Lock()
	defer p.pickMu.Unlock()
	cands := p.Candidates(maxAge)
	p.matchPrefixes(cands, blocks)
	addr, scores := pick(cands, w, tieBreak)
	if addr != "" {
		p.recordPick(addr, blocks)
	}
	return addr, cands, scores
}

func (p *Pool) matchPrefixes(cands []Candidate, blocks []uint64) {
	if len(blocks) == 0 {
		return
	}
	p.mu.RLock()
	defer p.mu.RUnlock()
	for i, c := range cands {
		if ep, ok := p.eps[c.Addr]; ok {
			cands[i].Prefix = float64(ep.prefixes.match(blocks)) / float64(len(blocks))
		}
	}
}

func (p *Pool) recordPick(addr string, blocks []uint64) {
	p.mu.RLock()
	defer p.mu.RUnlock()
	if ep, ok := p.eps[addr]; ok {
		ep.prefixes.add(blocks)
		ep.mu.Lock()
		ep.picks++
		if p.countInFlight {
			ep.sent = append(ep.sent, time.Now())
		}
		ep.mu.Unlock()
	}
}

// EndpointStatus is one row of /debug/pool.
type EndpointStatus struct {
	Addr      string  `json:"addr"`
	Waiting   float64 `json:"waiting"`
	Running   float64 `json:"running"`
	KVUsage   float64 `json:"kv_usage"`
	InFlight  int     `json:"in_flight"`
	AgeMillis int64   `json:"metrics_age_ms"`
	Picks     uint64  `json:"picks"`
	Error     string  `json:"error,omitempty"`
}

func (p *Pool) Status() []EndpointStatus {
	p.mu.RLock()
	defer p.mu.RUnlock()
	out := make([]EndpointStatus, 0, len(p.eps))
	for _, ep := range p.eps {
		ep.mu.Lock()
		s := EndpointStatus{Addr: ep.addr, Waiting: ep.m.Waiting, Running: ep.m.Running,
			KVUsage: ep.m.KVUsage, InFlight: len(ep.sent), AgeMillis: time.Since(ep.at).Milliseconds(), Picks: ep.picks}
		if ep.err != nil {
			s.Error = ep.err.Error()
		}
		ep.mu.Unlock()
		out = append(out, s)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Addr < out[j].Addr })
	return out
}
