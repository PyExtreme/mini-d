package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	typev3 "github.com/envoyproxy/go-control-plane/envoy/type/v3"
)

func poolWith(eps map[string]Metrics) *Pool {
	p := NewPool("unused", "8000", 100*time.Millisecond)
	for addr, m := range eps {
		p.eps[addr] = &endpoint{addr: addr, cancel: func() {}, m: m, at: time.Now()}
	}
	return p
}

func TestRouteSetsDestinationHeader(t *testing.T) {
	p := poolWith(map[string]Metrics{
		"10.0.0.1:8000": {Waiting: 6, Running: 5},
		"10.0.0.2:8000": {Waiting: 0, Running: 2},
	})
	s := &picker{pool: p, weights: Weights{Queue: 1, KV: 1}, header: "x-gateway-destination-endpoint", maxAge: time.Second}

	hr := s.route().GetRequestHeaders()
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

	ir := s.route().GetImmediateResponse()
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
