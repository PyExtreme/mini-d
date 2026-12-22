package main

import (
	"bufio"
	"bytes"
	"errors"
	"strconv"
	"strings"
)

// Metrics is what the picker reads from one model server's /metrics page.
type Metrics struct {
	Waiting float64 // vllm:num_requests_waiting, requests queued in the server
	Running float64 // vllm:num_requests_running, the current batch
	KVUsage float64 // vllm:kv_cache_usage_perc, 0 to 1
}

// parseMetrics reads the Prometheus text format. A gauge reported once per
// label set (one per model, for example) is summed.
func parseMetrics(body []byte) (Metrics, error) {
	var m Metrics
	var seen bool
	sc := bufio.NewScanner(bytes.NewReader(body))
	sc.Buffer(make([]byte, 64*1024), 1024*1024)
	for sc.Scan() {
		line := sc.Text()
		if line == "" || line[0] == '#' {
			continue
		}
		name := line
		if i := strings.IndexAny(line, "{ "); i >= 0 {
			name = line[:i]
		}
		var dst *float64
		switch name {
		case "vllm:num_requests_waiting":
			dst = &m.Waiting
		case "vllm:num_requests_running":
			dst = &m.Running
		case "vllm:kv_cache_usage_perc":
			dst = &m.KVUsage
		default:
			continue
		}
		rest := line[len(name):]
		if i := strings.LastIndexByte(rest, '}'); i >= 0 {
			rest = rest[i+1:]
		}
		fields := strings.Fields(rest)
		if len(fields) == 0 {
			continue
		}
		v, err := strconv.ParseFloat(fields[0], 64)
		if err != nil {
			continue
		}
		*dst += v
		if dst != &m.KVUsage {
			seen = true
		}
	}
	if err := sc.Err(); err != nil {
		return Metrics{}, err
	}
	if !seen {
		return Metrics{}, errors.New("no vllm:num_requests_* metrics on the page")
	}
	return m, nil
}
