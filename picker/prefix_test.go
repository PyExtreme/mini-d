package main

import (
	"encoding/json"
	"io"
	"strings"
	"testing"
	"time"

	extprocfilterv3 "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/http/ext_proc/v3"
	extprocv3 "github.com/envoyproxy/go-control-plane/envoy/service/ext_proc/v3"
	"google.golang.org/grpc"
)

func completion(t *testing.T, model, prompt string) []byte {
	t.Helper()
	b, err := json.Marshal(map[string]any{"model": model, "prompt": prompt})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func shared(a, b []uint64) int {
	n := 0
	for n < len(a) && n < len(b) && a[n] == b[n] {
		n++
	}
	return n
}

func TestPromptBlocksShareOnlyTheCommonPrefix(t *testing.T) {
	system := strings.Repeat("s", 3*blockChars)
	a := promptBlocks(completion(t, "m", system+strings.Repeat("a", 2*blockChars)))
	b := promptBlocks(completion(t, "m", system+strings.Repeat("b", 2*blockChars)))
	if len(a) != 5 || len(b) != 5 || shared(a, b) != 3 {
		t.Fatalf("%d and %d blocks, %d shared", len(a), len(b), shared(a, b))
	}
	if n := shared(a, promptBlocks(completion(t, "other", system))); n != 0 {
		t.Errorf("another model shares %d blocks, want 0", n)
	}
}

func TestPromptBlocksChatHistoryGrows(t *testing.T) {
	msg := func(role, c string) map[string]string { return map[string]string{"role": role, "content": c} }
	chat := func(m ...map[string]string) []byte {
		b, _ := json.Marshal(map[string]any{"model": "m", "messages": m})
		return b
	}
	sys, q := msg("system", strings.Repeat("s", 1000)), msg("user", strings.Repeat("q", 1000))
	one := promptBlocks(chat(sys, q))
	two := promptBlocks(chat(sys, q, msg("assistant", "ok"), msg("user", strings.Repeat("r", 500))))
	if len(one) < 7 || shared(one, two) != len(one) {
		t.Fatalf("turn 2 shares %d of turn 1's %d blocks", shared(one, two), len(one))
	}
}

func TestPromptBlocksWithoutAPrompt(t *testing.T) {
	for _, body := range []string{"", "not json", `{"model":"m"}`, `{"prompt":"short"}`, `[]`} {
		if b := promptBlocks([]byte(body)); len(b) != 0 {
			t.Errorf("%q gave %d blocks", body, len(b))
		}
	}
	if b := promptBlocks(completion(t, "m", strings.Repeat("x", 2*maxBlocks*blockChars))); len(b) != maxBlocks {
		t.Errorf("long prompt gave %d blocks, want %d", len(b), maxBlocks)
	}
}

func TestPrefixIndexEvictsOldestTailFirst(t *testing.T) {
	x := newPrefixIndex(4)
	x.add([]uint64{1, 2, 3})
	x.add([]uint64{7, 8})
	if len(x.pos) != 4 || x.lru.Len() != 4 {
		t.Fatalf("holds %d blocks, want 4", len(x.pos))
	}
	if got := x.match([]uint64{1, 2, 3}); got != 2 {
		t.Errorf("matched %d, want 2: only the tail should be gone", got)
	}
	if got := x.match([]uint64{7, 8, 9}); got != 2 {
		t.Errorf("matched %d, want 2", got)
	}
}

func TestPickIgnoresPrefixOfABusyPod(t *testing.T) {
	w := Weights{Queue: 1, KV: 1, Prefix: 3, PrefixMaxQueue: 5}
	c := []Candidate{{Addr: "warm", M: Metrics{Waiting: 5}, Prefix: 1}, {Addr: "cold"}}
	if got, _ := pick(c, w, first); got != "warm" {
		t.Fatalf("queue at the limit: picked %s, want warm", got)
	}
	c[0].InFlight = 1
	if got, _ := pick(c, w, first); got != "cold" {
		t.Fatalf("queue over the limit: picked %s, want cold", got)
	}
}

func TestSamePrefixSticksThenSpillsOver(t *testing.T) {
	p := poolWith(map[string]Metrics{"10.0.0.1:8000": {}, "10.0.0.2:8000": {}, "10.0.0.3:8000": {}})
	w := Weights{Queue: 1, KV: 1, Prefix: 3, PrefixMaxQueue: 5}
	last := func(n int) int { return n - 1 }
	blocks := promptBlocks(completion(t, "m", strings.Repeat("s", 2000)))

	for i := range 6 {
		if got, _, _ := p.Pick(time.Minute, w, blocks, last); got != "10.0.0.3:8000" {
			t.Fatalf("request %d went to %s, want the pod that has the prefix", i, got)
		}
	}
	if got, _, _ := p.Pick(time.Minute, w, blocks, last); got == "10.0.0.3:8000" {
		t.Fatal("a pod with 6 queued requests still won on its prefix")
	}
}

type fakeStream struct {
	grpc.ServerStream
	in  []*extprocv3.ProcessingRequest
	out []*extprocv3.ProcessingResponse
}

func (f *fakeStream) Send(r *extprocv3.ProcessingResponse) error {
	f.out = append(f.out, r)
	return nil
}
func (f *fakeStream) Recv() (*extprocv3.ProcessingRequest, error) {
	if len(f.in) == 0 {
		return nil, io.EOF
	}
	r := f.in[0]
	f.in = f.in[1:]
	return r, nil
}

func TestProcessPicksOncePerRequest(t *testing.T) {
	headers := func(mode extprocfilterv3.ProcessingMode_BodySendMode, end bool) *extprocv3.ProcessingRequest {
		return &extprocv3.ProcessingRequest{
			ProtocolConfig: &extprocv3.ProtocolConfiguration{RequestBodyMode: mode},
			Request:        &extprocv3.ProcessingRequest_RequestHeaders{RequestHeaders: &extprocv3.HttpHeaders{EndOfStream: end}},
		}
	}
	body := &extprocv3.ProcessingRequest{Request: &extprocv3.ProcessingRequest_RequestBody{
		RequestBody: &extprocv3.HttpBody{Body: completion(t, "m", strings.Repeat("s", 2000)), EndOfStream: true}}}

	for _, tc := range []struct {
		name   string
		in     []*extprocv3.ProcessingRequest
		onBody bool
	}{
		{"buffered POST", []*extprocv3.ProcessingRequest{headers(extprocfilterv3.ProcessingMode_BUFFERED, false), body}, true},
		{"buffered GET", []*extprocv3.ProcessingRequest{headers(extprocfilterv3.ProcessingMode_BUFFERED, true)}, false},
		{"headers only", []*extprocv3.ProcessingRequest{headers(extprocfilterv3.ProcessingMode_NONE, false)}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := poolWith(map[string]Metrics{"10.0.0.1:8000": {}})
			s := &picker{pool: p, weights: Weights{Queue: 1, Prefix: 3, PrefixMaxQueue: 5}, header: "x", maxAge: time.Minute}
			f := &fakeStream{in: tc.in}
			if err := s.Process(f); err != nil {
				t.Fatal(err)
			}
			if len(f.out) != len(tc.in) {
				t.Fatalf("%d replies to %d messages", len(f.out), len(tc.in))
			}
			onHeaders := f.out[0].GetRequestHeaders().GetResponse().GetHeaderMutation() != nil
			onBody := f.out[len(f.out)-1].GetRequestBody().GetResponse().GetHeaderMutation() != nil
			if onBody != tc.onBody || onHeaders == tc.onBody {
				t.Errorf("destination set on headers=%v body=%v", onHeaders, onBody)
			}
			if n := p.Status()[0].Picks; n != 1 {
				t.Errorf("%d picks, want 1", n)
			}
			if n := len(p.eps["10.0.0.1:8000"].prefixes.pos); (n > 0) != tc.onBody {
				t.Errorf("%d prefix blocks remembered", n)
			}
		})
	}
}
