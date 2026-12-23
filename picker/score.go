package main

// Weights set how much each signal counts. Both scores are 0 (bad) to 1 (good).
type Weights struct {
	Queue float64
	KV    float64
}

// Candidate is one model server with its latest metrics.
type Candidate struct {
	Addr     string // ip:port
	M        Metrics
	InFlight int // requests sent here that the metrics don't show yet
}

func (c Candidate) queue() float64 { return c.M.Waiting + float64(c.InFlight) }

// pick returns the address with the highest
//
//	score = Queue * (1 - queue/maxQueue) + KV * (1 - kvUsage)
//
// and every candidate's score, where queue = waiting + in-flight. The queue is
// normalised against the longest queue in the pool, so the emptiest pod gets a
// full point. Ties go to tieBreak(n), which returns an index below n.
func pick(c []Candidate, w Weights, tieBreak func(n int) int) (string, []float64) {
	if len(c) == 0 {
		return "", nil
	}
	maxQueue := 0.0
	for _, x := range c {
		maxQueue = max(maxQueue, x.queue())
	}
	scores := make([]float64, len(c))
	best := -1.0
	for i, x := range c {
		queueScore := 1.0
		if maxQueue > 0 {
			queueScore = 1 - x.queue()/maxQueue
		}
		kvScore := 1 - x.M.KVUsage
		scores[i] = w.Queue*queueScore + w.KV*kvScore
		if scores[i] > best {
			best = scores[i]
		}
	}
	var top []int
	for i, s := range scores {
		if best-s < 1e-9 {
			top = append(top, i)
		}
	}
	return c[top[tieBreak(len(top))]].Addr, scores
}
