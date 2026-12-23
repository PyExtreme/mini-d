package main

import (
	"errors"
	"io"
	"log"
	"math/rand/v2"
	"time"

	corev3 "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	extprocfilterv3 "github.com/envoyproxy/go-control-plane/envoy/extensions/filters/http/ext_proc/v3"
	extprocv3 "github.com/envoyproxy/go-control-plane/envoy/service/ext_proc/v3"
	typev3 "github.com/envoyproxy/go-control-plane/envoy/type/v3"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// maxRequestBytes is the largest message we accept from Envoy. It must be above
// the listener's per_connection_buffer_limit_bytes, which caps the body.
const maxRequestBytes = 8 << 20

// picker answers Envoy's ext_proc calls. Envoy sends each request's headers and
// then its body; the picker replies with a header naming the pod, and Envoy's
// ORIGINAL_DST cluster sends the request to that address.
type picker struct {
	extprocv3.UnimplementedExternalProcessorServer
	pool    *Pool
	weights Weights
	header  string
	maxAge  time.Duration
	verbose bool
}

func (s *picker) Process(stream extprocv3.ExternalProcessor_ProcessServer) error {
	bodyMode := extprocfilterv3.ProcessingMode_NONE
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
		if c := req.GetProtocolConfig(); c != nil {
			bodyMode = c.RequestBodyMode
		}
		var resp *extprocv3.ProcessingResponse
		switch r := req.Request.(type) {
		case *extprocv3.ProcessingRequest_RequestHeaders:
			if bodyMode == extprocfilterv3.ProcessingMode_BUFFERED && !r.RequestHeaders.EndOfStream {
				resp = headersResponse(nil) // pick once the body is here
				break
			}
			resp = s.route(nil, headersResponse)
		case *extprocv3.ProcessingRequest_RequestBody:
			if bodyMode != extprocfilterv3.ProcessingMode_BUFFERED {
				resp = bodyResponse(nil)
				break
			}
			resp = s.route(promptBlocks(r.RequestBody.Body), bodyResponse)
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

func headersResponse(c *extprocv3.CommonResponse) *extprocv3.ProcessingResponse {
	return &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_RequestHeaders{
		RequestHeaders: &extprocv3.HeadersResponse{Response: c}}}
}

func bodyResponse(c *extprocv3.CommonResponse) *extprocv3.ProcessingResponse {
	return &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_RequestBody{
		RequestBody: &extprocv3.BodyResponse{Response: c}}}
}

// route picks a pod and returns the header naming it, wrapped for the phase
// Envoy is in.
func (s *picker) route(blocks []uint64, wrap func(*extprocv3.CommonResponse) *extprocv3.ProcessingResponse) *extprocv3.ProcessingResponse {
	addr, cands, scores := s.pool.Pick(s.maxAge, s.weights, blocks, rand.IntN)
	if addr == "" {
		log.Printf("no endpoint with fresh metrics, returning 503")
		return &extprocv3.ProcessingResponse{Response: &extprocv3.ProcessingResponse_ImmediateResponse{
			ImmediateResponse: &extprocv3.ImmediateResponse{
				Status: &typev3.HttpStatus{Code: typev3.StatusCode_ServiceUnavailable},
				Body:   []byte("mini-d picker: no ready model server\n"),
			}}}
	}
	if s.verbose {
		for i, c := range cands {
			log.Printf("  %s waiting=%.0f in_flight=%d running=%.0f kv=%.2f prefix=%.2f score=%.3f", c.Addr, c.M.Waiting, c.InFlight, c.M.Running, c.M.KVUsage, c.Prefix, scores[i])
		}
		log.Printf("picked %s", addr)
	}
	return wrap(&extprocv3.CommonResponse{
		ClearRouteCache: true,
		HeaderMutation: &extprocv3.HeaderMutation{SetHeaders: []*corev3.HeaderValueOption{{
			Header:       &corev3.HeaderValue{Key: s.header, RawValue: []byte(addr)},
			AppendAction: corev3.HeaderValueOption_OVERWRITE_IF_EXISTS_OR_ADD,
		}}},
	})
}
