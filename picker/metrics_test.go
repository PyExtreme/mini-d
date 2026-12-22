package main

import "testing"

const vllmSample = `# HELP vllm:num_requests_running Number of requests currently running on GPU.
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0",model_name="Qwen/Qwen3-0.6B"} 3.0
# HELP vllm:num_requests_waiting Number of requests waiting to be processed.
# TYPE vllm:num_requests_waiting gauge
vllm:num_requests_waiting{engine="0",model_name="Qwen/Qwen3-0.6B"} 7.0
vllm:num_requests_waiting_by_reason{reason="capacity"} 7.0
vllm:kv_cache_usage_perc{engine="0",model_name="Qwen/Qwen3-0.6B"} 0.42
vllm:request_success_total{finished_reason="stop"} 12.0
`

func TestParseMetrics(t *testing.T) {
	m, err := parseMetrics([]byte(vllmSample))
	if err != nil {
		t.Fatal(err)
	}
	want := Metrics{Waiting: 7, Running: 3, KVUsage: 0.42}
	if m != want {
		t.Fatalf("got %+v, want %+v", m, want)
	}
}

func TestParseMetricsSumsLabelSets(t *testing.T) {
	body := "vllm:num_requests_waiting{model_name=\"a\"} 2\nvllm:num_requests_waiting{model_name=\"b\"} 3\nvllm:num_requests_running 1\n"
	m, err := parseMetrics([]byte(body))
	if err != nil {
		t.Fatal(err)
	}
	if m.Waiting != 5 || m.Running != 1 {
		t.Fatalf("got %+v", m)
	}
}

func TestParseMetricsRejectsNonVLLM(t *testing.T) {
	if _, err := parseMetrics([]byte("go_goroutines 12\n")); err == nil {
		t.Fatal("expected an error for a page with no vLLM queue metrics")
	}
}
