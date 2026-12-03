//go:build linux || darwin

package preparation_test

import (
	"encoding/json"
	"fmt"
	"testing"
)

// Adapt only the origin fixture's lookups. A checkpoint is not a correlated tool
// response: it exposes verified execution facts and retained corrections instead.
// Return a common test view without changing the provider request or audit trail.
func modelOriginCheckpointResult(q map[string]any, callID string) (map[string]any, error) {
	if result, err := modelToolResult(q, callID); err == nil {
		return result, nil
	}
	task, err := scenarioTask(q)
	if err != nil {
		return nil, err
	}
	checkpoint, _ := task["conversation_checkpoint"].(map[string]any)
	if checkpoint["history_provenance"] != "harness-local-checkpoint" {
		return nil, fmt.Errorf("missing verified checkpoint for %s", callID)
	}
	switch callID {
	case "invoke":
		evidence, _ := task["evidence"].(map[string]any)
		executions, _ := evidence["executions"].([]any)
		// This fixture submits exactly one valid target invocation. Do not guess
		// which execution belongs to it if the model-visible state is ambiguous.
		if len(executions) != 1 {
			return nil, fmt.Errorf("expected one retained execution, got %d", len(executions))
		}
		execution, _ := executions[0].(map[string]any)
		handle, _ := execution["execution"].(string)
		if handle == "" || execution["status"] != "completed" {
			return nil, fmt.Errorf("checkpoint lost completed execution: %v", execution)
		}
		observations, _ := execution["observations"].([]any)
		var feedback []any
		for _, item := range observations {
			observation, _ := item.(map[string]any)
			readable, _ := observation["readable"].([]any)
			for _, ref := range readable {
				entry, _ := ref.(map[string]any)
				if handle, ok := entry["handle"].(string); ok && handle != "" {
					feedback = append(feedback, map[string]any{"observation": handle})
				}
			}
		}
		if len(feedback) != 1 {
			return nil, fmt.Errorf("expected one readable observation, got %d", len(feedback))
		}
		return map[string]any{"execution": handle, "observations": feedback}, nil
	case "invalid-origin":
		corrections, _ := checkpoint["validation_corrections"].([]any)
		// This fixture has one rejected submission before its valid invocation.
		if len(corrections) == 1 {
			diagnostic, _ := corrections[0].(map[string]any)
			correction, _ := diagnostic["correction"].(string)
			if diagnostic["execution_occurred"] == "no" && diagnostic["resubmission_safe"] == true && correction != "" {
				return map[string]any{"diagnostic": diagnostic}, nil
			}
		}
	}
	return nil, fmt.Errorf("missing unambiguous checkpoint facts for %s", callID)
}

func assertOriginCheckpoints(t *testing.T, requests [][]byte, mode string) {
	t.Helper()
	assertProcessConversationPrefixes(t, requests)
	execution, correction := false, false
	for _, raw := range requests {
		var request map[string]any
		if err := json.Unmarshal(raw, &request); err != nil {
			t.Fatal(err)
		}
		task, err := scenarioTask(request)
		if err != nil {
			t.Fatal(err)
		}
		checkpoint, _ := task["conversation_checkpoint"].(map[string]any)
		sizing, _ := checkpoint["context_sizing"].(map[string]any)
		if sizing["reason"] == nil {
			continue
		}
		if _, err := modelToolResult(request, "invoke"); err != nil {
			if _, err := modelOriginCheckpointResult(request, "invoke"); err == nil {
				execution = true
			}
		}
		if _, err := modelToolResult(request, "invalid-origin"); err != nil {
			if _, err := modelOriginCheckpointResult(request, "invalid-origin"); err == nil {
				correction = true
			}
		}
	}
	if !execution || mode == "corrected-size" && !correction {
		t.Fatalf("checkpoint fallback not exercised: execution=%v correction=%v", execution, correction)
	}
}
