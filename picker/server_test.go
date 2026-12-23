package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	typev3 "github.com/envoyproxy/go-control-plane/envoy/type/v3"
)

func poolWith(eps map[string]Metrics) *Pool {
	p := NewPool("unused", "8000", 100*time.Millisecond)
	for addr, m := range eps {
		p.eps[addr] = &endpoint{addr: addr, cancel: func() {}, m: m, at: time.Now(), prefixes: newPrefixIndex(indexBlocks)}
	}
	return p
}

func TestRouteSetsDestinationHeader(t *testing.T) {
	p := poolWith(map[string]Metrics{
		"10.0.0.1:8000": {Waiting: 6, Running: 5},
		"10.0.0.2:8000": {Waiting: 0, Running: 2},
	})
	s := &picker{pool: p, weights: Weights{Queue: 1, KV: 1}, header: "x-gateway-destination-endpoint", maxAge: time.Second}

	hr := s.route(nil, headersResponse).GetRequestHeaders()
	if hr == nil {
		t.Fatal("expected a request headers response")
	}
	if !hr.Response.ClearRouteCache {
		t.Error("route cache must be cleared so Envoy re-reads the header")
	}
	set := hr.Response.HeaderMutation.SetHeaders
	if len(set) != 1 || set[0].Header.Key != "x-gateway-destination-endpoint" || string(set[0].Header.RawValue) != "10.0.0.2:8000" {
		t.Fatalf("got header mutation %v", set)
	}
	if got := p.Status()[1].Picks; got != 1 {
		t.Errorf("picks for 10.0.0.2 = %d, want 1", got)
	}
}

func TestRouteSkipsStaleMetricsAnd503sWhenNoneLeft(t *testing.T) {
	p := poolWith(map[string]Metrics{"10.0.0.1:8000": {}})
	p.eps["10.0.0.1:8000"].at = time.Now().Add(-5 * time.Second)
	s := &picker{pool: p, weights: Weights{Queue: 1, KV: 1}, header: "x", maxAge: time.Second}

	ir := s.route(nil, headersResponse).GetImmediateResponse()
	if ir == nil || ir.Status.Code != typev3.StatusCode_ServiceUnavailable {
		t.Fatalf("want an immediate 503, got %v", ir)
	}
}

func TestScrape(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/metrics" {
			http.NotFound(w, r)
			return
		}
		w.Write([]byte(vllmSample))
	}))
	defer srv.Close()

	p := NewPool("unused", "8000", time.Second)
	m, err := p.scrape(context.Background(), strings.TrimPrefix(srv.URL, "http://"))
	if err != nil {
		t.Fatal(err)
	}
	if m.Waiting != 7 || m.Running != 3 {
		t.Fatalf("got %+v", m)
	}
}

func TestBurstBetweenScrapesSpreadsEvenly(t *testing.T) {
	p := poolWith(map[string]Metrics{"10.0.0.1:8000": {}, "10.0.0.2:8000": {}, "10.0.0.3:8000": {}})
	s := &picker{pool: p, weights: Weights{Queue: 1, KV: 1}, header: "x", maxAge: time.Minute}

	var wg sync.WaitGroup
	for range 300 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			s.route(nil, headersResponse)
		}()
	}
	wg.Wait()
	for _, ep := range p.Status() {
		if ep.Picks != 100 {
			t.Errorf("%s got %d of 300 requests, want 100", ep.Addr, ep.Picks)
		}
	}
}

func TestBurstDoesNotAllGoToTheShortestQueue(t *testing.T) {
	p := poolWith(map[string]Metrics{"10.0.0.1:8000": {Waiting: 0}, "10.0.0.2:8000": {Waiting: 2}})
	s := &picker{pool: p, weights: Weights{Queue: 1}, header: "x", maxAge: time.Minute}
	for range 10 {
		s.route(nil, headersResponse)
	}
	// 0 and 2 waiting plus 10 new requests levels out at 6 and 6.
	if st := p.Status(); st[0].Picks != 6 || st[1].Picks != 4 {
		t.Errorf("picks = %d and %d, want 6 and 4", st[0].Picks, st[1].Picks)
	}
}

func TestScrapeClearsOnlyPicksItCouldHaveSeen(t *testing.T) {
	now := time.Now()
	ep := &endpoint{sent: []time.Time{now.Add(-time.Second), now.Add(-settle / 2), now.Add(time.Millisecond)}}

	ep.observe(Metrics{}, errors.New("timeout"), now)
	if len(ep.sent) != 3 {
		t.Fatalf("a failed scrape cleared picks: %d left, want 3", len(ep.sent))
	}
	ep.observe(Metrics{Waiting: 1}, nil, now)
	if len(ep.sent) != 2 {
		t.Fatalf("%d picks left, want the 2 the scrape was too early to see", len(ep.sent))
	}
}
