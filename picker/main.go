// mini-d picker: a small endpoint picker for LLM model servers.
//
// Envoy calls it over ext_proc for every request. It polls each model
// server's /metrics, scores the pods on queue length, KV-cache use and
// how much of the prompt they have already seen, and tells Envoy which pod to
// send the request to.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"log"
	"net"
	"net/http"
	"os/signal"
	"syscall"
	"time"

	extprocv3 "github.com/envoyproxy/go-control-plane/envoy/service/ext_proc/v3"
	"google.golang.org/grpc"
	"google.golang.org/grpc/health"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
)

func main() {
	grpcAddr := flag.String("grpc", ":9002", "ext_proc gRPC listen address")
	httpAddr := flag.String("http", ":8081", "HTTP address for /healthz and /debug/pool")
	poolHost := flag.String("pool-host", "sim-pool", "headless Service whose DNS name lists the model server pods")
	port := flag.String("target-port", "8000", "model server port")
	interval := flag.Duration("poll", 100*time.Millisecond, "how often to scrape each pod's /metrics")
	maxAge := flag.Duration("max-age", time.Second, "ignore a pod whose last good scrape is older than this")
	wq := flag.Float64("w-queue", 1, "weight of the queue score")
	wkv := flag.Float64("w-kv", 1, "weight of the KV-cache score")
	wp := flag.Float64("w-prefix", 3, "weight of the prefix-match score, 0 turns it off")
	prefixMaxQueue := flag.Float64("prefix-max-queue", 5, "ignore a pod's prefix match when its queue is longer than this")
	inFlight := flag.Bool("count-inflight", true, "count requests sent since the last scrape as queued")
	header := flag.String("header", "x-gateway-destination-endpoint", "header that tells Envoy which pod to use")
	verbose := flag.Bool("v", false, "log every decision with all scores")
	flag.Parse()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	pool := NewPool(*poolHost, *port, *interval)
	pool.countInFlight = *inFlight
	go pool.Run(ctx, 2*time.Second)

	srv := grpc.NewServer(grpc.MaxRecvMsgSize(maxRequestBytes))
	extprocv3.RegisterExternalProcessorServer(srv, &picker{
		pool: pool, weights: Weights{Queue: *wq, KV: *wkv, Prefix: *wp, PrefixMaxQueue: *prefixMaxQueue}, header: *header, maxAge: *maxAge, verbose: *verbose,
	})
	hs := health.NewServer()
	healthpb.RegisterHealthServer(srv, hs)

	lis, err := net.Listen("tcp", *grpcAddr)
	if err != nil {
		log.Fatal(err)
	}
	go func() {
		<-ctx.Done()
		hs.Shutdown()
		srv.GracefulStop()
	}()

	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) { w.Write([]byte("ok\n")) })
	mux.HandleFunc("/readyz", func(w http.ResponseWriter, _ *http.Request) {
		if len(pool.Candidates(*maxAge)) == 0 {
			http.Error(w, "no model server with fresh metrics", http.StatusServiceUnavailable)
			return
		}
		w.Write([]byte("ok\n"))
	})
	mux.HandleFunc("/debug/pool", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(pool.Status())
	})
	go func() {
		if err := http.ListenAndServe(*httpAddr, mux); err != nil {
			log.Fatal(err)
		}
	}()

	log.Printf("mini-d picker: ext_proc on %s, pool %s:%s, poll %s, weights queue=%g kv=%g prefix=%g (queue <= %g)",
		*grpcAddr, *poolHost, *port, *interval, *wq, *wkv, *wp, *prefixMaxQueue)
	if err := srv.Serve(lis); err != nil {
		log.Fatal(err)
	}
}
