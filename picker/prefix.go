package main

import (
	"container/list"
	"encoding/json"
	"hash/maphash"
)

const (
	// blockChars is how much prompt one block covers, about 64 tokens.
	blockChars = 256
	// maxBlocks caps how far into a prompt we look, about 16k tokens.
	maxBlocks = 256
	// indexBlocks is how many blocks we remember per pod.
	indexBlocks = 32768
)

var hashSeed = maphash.MakeSeed()

// promptBlocks returns one hash per full block of the request's prompt. Each
// hash covers everything up to the end of its block, so two requests share
// hash i only if they agree on the model and the first i+1 blocks. A body with
// no prompt gives no blocks.
func promptBlocks(body []byte) []uint64 {
	var req struct {
		Model    string          `json:"model"`
		Prompt   json.RawMessage `json:"prompt"`
		Messages json.RawMessage `json:"messages"`
	}
	if json.Unmarshal(body, &req) != nil {
		return nil
	}
	text := []byte(req.Messages)
	if len(text) == 0 {
		text = req.Prompt
	}
	var h maphash.Hash
	h.SetSeed(hashSeed)
	h.WriteString(req.Model)
	h.WriteByte(0)
	var out []uint64
	for len(text) >= blockChars && len(out) < maxBlocks {
		h.Write(text[:blockChars])
		out = append(out, h.Sum64())
		text = text[blockChars:]
	}
	return out
}

// prefixIndex remembers which blocks were sent to one pod, dropping the least
// recently used. It is a guess at the pod's cache: the pod never confirms it.
type prefixIndex struct {
	max int
	lru *list.List // of uint64, most recent first
	pos map[uint64]*list.Element
}

func newPrefixIndex(max int) *prefixIndex {
	return &prefixIndex{max: max, lru: list.New(), pos: map[uint64]*list.Element{}}
}

// match returns how many leading blocks the pod has seen.
func (x *prefixIndex) match(blocks []uint64) int {
	for i, b := range blocks {
		if _, ok := x.pos[b]; !ok {
			return i
		}
	}
	return len(blocks)
}

// add records blocks last to first, so a prompt's tail is evicted before the
// start it depends on.
func (x *prefixIndex) add(blocks []uint64) {
	for i := len(blocks) - 1; i >= 0; i-- {
		b := blocks[i]
		if e, ok := x.pos[b]; ok {
			x.lru.MoveToFront(e)
			continue
		}
		x.pos[b] = x.lru.PushFront(b)
	}
	for x.lru.Len() > x.max {
		delete(x.pos, x.lru.Remove(x.lru.Back()).(uint64))
	}
}
