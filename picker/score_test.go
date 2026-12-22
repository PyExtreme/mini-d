package main

import "testing"

func first(int) int { return 0 }

func TestPickPrefersShorterQueue(t *testing.T) {
	c := []Candidate{
		{Addr: "a", M: Metrics{Waiting: 8, KVUsage: 0.2}},
		{Addr: "b", M: Metrics{Waiting: 2, KVUsage: 0.2}},
	}
	if got, _ := pick(c, Weights{Queue: 1, KV: 1}, first); got != "b" {
		t.Fatalf("picked %s, want b", got)
	}
}

func TestPickPrefersFreerKVWhenQueuesEqual(t *testing.T) {
	c := []Candidate{
		{Addr: "a", M: Metrics{KVUsage: 0.9}},
		{Addr: "b", M: Metrics{KVUsage: 0.3}},
	}
	if got, _ := pick(c, Weights{Queue: 1, KV: 1}, first); got != "b" {
		t.Fatalf("picked %s, want b", got)
	}
}

func TestPickWeightsTradeOff(t *testing.T) {
	// a: short queue, nearly full KV. b: longer queue, empty KV.
	c := []Candidate{
		{Addr: "a", M: Metrics{Waiting: 1, KVUsage: 0.95}},
		{Addr: "b", M: Metrics{Waiting: 4, KVUsage: 0.0}},
	}
	if got, _ := pick(c, Weights{Queue: 1, KV: 0}, first); got != "a" {
		t.Fatalf("queue-only picked %s, want a", got)
	}
	if got, _ := pick(c, Weights{Queue: 0, KV: 1}, first); got != "b" {
		t.Fatalf("kv-only picked %s, want b", got)
	}
}

func TestPickBreaksTiesRandomly(t *testing.T) {
	c := []Candidate{{Addr: "a"}, {Addr: "b"}, {Addr: "c"}}
	last := func(n int) int { return n - 1 }
	if got, _ := pick(c, Weights{Queue: 1, KV: 1}, last); got != "c" {
		t.Fatalf("picked %s, want the tie-breaker's choice c", got)
	}
}

func TestPickEmpty(t *testing.T) {
	if got, _ := pick(nil, Weights{Queue: 1, KV: 1}, first); got != "" {
		t.Fatalf("picked %q from no candidates", got)
	}
}
