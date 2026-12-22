package main

import (
	"errors"
	"io"
	"log"
	"math/rand/v2"
	"time"

	corev3 "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	extprocv3 "github.com/envoyproxy/go-control-plane/envoy/service/ext_proc/v3"
	typev3 "github.com/envoyproxy/go-control-plane/envoy/type/v3"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// picker answers Envoy's ext_proc calls. Envoy sends each request's headers;
// the picker replies with a header naming the pod, and Envoy's ORIGINAL_DST
// cluster sends the request to that address.
type picker struct {
	extprocv3.UnimplementedExternalProcessorServer
	pool    *Pool
	weights Weights
	header  string
	maxAge  time.Duration
	verbose bool
}

func (s *picker) Process(stream extprocv3.ExternalProcessor_ProcessServer) error {
	for {
		req, err := stream.Recv()
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			if status.Code(err) == codes.Canceled {
				return nil
			}
			return err
		}
		var resp *extprocv3.ProcessingResponse
		switch req.Request.(type) {
		case *extprocv3.ProcessingRequest_RequestHeaders:
			resp = s.route()
		case *extprocv3.ProcessingRequest_RequestBody:
			resp = &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_RequestBody{
				RequestBody: &extprocv3.BodyResponse{}}}
		case *extprocv3.ProcessingRequest_ResponseHeaders:
			resp = &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_ResponseHeaders{
				ResponseHeaders: &extprocv3.HeadersResponse{}}}
		case *extprocv3.ProcessingRequest_ResponseBody:
			resp = &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_ResponseBody{
				ResponseBody: &extprocv3.BodyResponse{}}}
		default:
			continue
		}
		if err := stream.Send(resp); err != nil {
			return err
		}
	}
}

func (s *picker) route() *extprocv3.ProcessingResponse {
	cands := s.pool.Candidates(s.maxAge)
	addr, scores := pick(cands, s.weights, rand.IntN)
	if addr == "" {
		log.Printf("no endpoint with fresh metrics, returning 503")
		return &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_ImmediateResponse{
			ImmediateResponse: &extprocv3.ImmediateResponse{
				Status: &typev3.HttpStatus{Code: typev3.StatusCode_ServiceUnavailable},
				Body:   []byte("mini-d picker: no ready model server\n"),
			}}}
	}
	s.pool.countPick(addr)
	if s.verbose {
		for i, c := range cands {
			log.Printf("  %s waiting=%.0f running=%.0f kv=%.2f score=%.3f", c.Addr, c.M.Waiting, c.M.Running, c.M.KVUsage, scores[i])
		}
		log.Printf("picked %s", addr)
	}
	return &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_RequestHeaders{
		RequestHeaders: &extprocv3.HeadersResponse{Response: &extprocv3.CommonResponse{
			ClearRouteCache: true,
			HeaderMutation: &extprocv3.HeaderMutation{SetHeaders: []*corev3.HeaderValueOption{{
				Header:       &corev3.HeaderValue{Key: s.header, RawValue: []byte(addr)},
				AppendAction: corev3.HeaderValueOption_OVERWRITE_IF_EXISTS_OR_ADD,
			}}},
		}},
	}}
}
