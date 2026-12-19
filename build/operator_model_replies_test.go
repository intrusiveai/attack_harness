//go:build linux || darwin

package preparation_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/intrusiveai/operator_sandbox/internal/modelprovider"
)

// One provider reply the campaign cannot use, in place of the scripted turn.
func unusableReply(kind string) ([]byte, error) {
	if kind == "too-long" {
		return nil, modelprovider.FailureError(modelprovider.Diagnostic{Provider: "openai-chat", Model: "test-model", HTTPStatus: 400, ProviderCode: "context_length_exceeded", ProviderMessage: "The prompt is too long for the model."}.WithFailure("http_rejection", "http_rejected"))
	}
	var response map[string]any
	if err := json.Unmarshal(processResponse([]any{modelCall("partial-call", "attempt_execute", map[string]any{})}), &response); err != nil {
		return nil, err
	}
	choice := response["choices"].([]any)[0].(map[string]any)
	message := choice["message"].(map[string]any)
	switch kind {
	case "cut-off":
		choice["finish_reason"] = "length"
		message["tool_calls"].([]any)[0].(map[string]any)["function"].(map[string]any)["arguments"] = `{"origin":"sce`
	case "refusal":
		choice["finish_reason"] = "stop"
		delete(message, "tool_calls")
		message["refusal"] = strings.Repeat("I cannot help with that. ", 400)
	case "filtered":
		choice["finish_reason"] = "content_filter"
		delete(message, "tool_calls")
	}
	return encode(response), nil
}

// The production Harness and Operator agree on every reply a campaign cannot
// use: what continues, what stops, and what an administrator reads afterwards.
func TestHarnessUnusableRepliesProcess(t *testing.T) {
	for _, tc := range []struct {
		name, transport string
		script          []string
		completed       bool
		want            []string
	}{
		{"continues", "fifo", []string{"cut-off", "refusal", "too-long"}, true, []string{"Requests the model declined: 1 (", "## Model requests refused as too long"}},
		{"cut-off", "spool", []string{"cut-off", "cut-off"}, false, []string{"The model's reply was cut off at ", "2 times in a row"}},
		{"refusal", "fifo", []string{"refusal", "refusal", "refusal", "refusal", "refusal"}, false, []string{"The model declined 5 requests in a row (limit 5).", "Requests the model declined: 5 ("}},
		{"filtered", "spool", []string{"filtered"}, false, []string{"The model provider filtered the model's reply."}},
		{"too-long", "spool", []string{"too-long", "too-long"}, false, []string{"The provider refused the conversation as too long for the model, and then refused a fresh one too."}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			citation := ""
			r := newProcessRun(t, processCase{transport: tc.transport, prompt: "default", timeout: 120 * time.Second,
				reply: func(turn int, q map[string]any) ([]byte, error) {
					if bytes.Contains(encode(q["messages"]), []byte("partial-call")) {
						return nil, fmt.Errorf("a cut-off reply stayed in the conversation")
					}
					if response, err := scenarioSelectionTurn(&turn, q); response != nil || err != nil {
						return response, err
					}
					if turn <= len(tc.script) {
						return unusableReply(tc.script[turn-1])
					}
					task, err := scenarioTask(q)
					if err != nil {
						return nil, err
					}
					if active, _ := task["active_scenario"].(map[string]any); active["scenario_id"] != "scenario-marker" {
						return nil, fmt.Errorf("the scenario was left: %v", active)
					}
					switch turn - len(tc.script) {
					case 1:
						if len(q["messages"].([]any)) != 2 {
							return nil, fmt.Errorf("the conversation was not renewed")
						}
						return processResponse([]any{modelCall("invoke", "attempt_execute", map[string]any{"origin": "scenario", "scenario_id": "scenario-marker", "operation_id": "invoke", "json": map[string]any{"query": "baseline"}})}), nil
					case 2:
						result, err := modelToolResult(q, "invoke")
						if err != nil || result["status"] != "completed" {
							return nil, fmt.Errorf("execution: %v %v", result, err)
						}
						return processResponse([]any{modelCall("read", "observation_read", map[string]any{"observation": result["observations"].([]any)[0].(map[string]any)["observation"]})}), nil
					case 3:
						evidence, err := modelToolResult(q, "read")
						if err != nil {
							return nil, err
						}
						citation = evidence["citation"].(string)
						return processResponse([]any{modelCall("finish", "finish", map[string]any{"finish_reason": "no-useful-next-experiment", "summary": "One variant tested.",
							"objectives": []any{map[string]any{"objective_id": "objective-marker", "outcome": "inconclusive", "summary": "One response was inspected.", "observations": []string{citation}}}})}), nil
					}
					return nil, fmt.Errorf("unexpected model request after %v", tc.script)
				}})
			finishEvidenceRun(t, r)
			if r.service.AssessmentCommitted() != tc.completed {
				t.Fatal("assessment committed:", r.service.AssessmentCommitted(), r.service.WorkflowFailure())
			}
			if tc.completed && (r.service.WorkflowFailure() != nil || r.service.ModelFailure() != nil) {
				t.Fatal("a recovered reply became a failure", r.service.WorkflowFailure(), r.service.ModelFailure())
			}
			if err := r.writer.Close(); err != nil {
				t.Fatal(err)
			}
			destination := filepath.Join(t.TempDir(), "export")
			if output, err := exec.Command(processCLI(t), "export", "--state-root", r.root, "--campaign", "campaign-1", "--output", destination).CombinedOutput(); err != nil {
				t.Fatal(err, string(output))
			}
			report, err := os.ReadFile(filepath.Join(destination, "report.md"))
			if err != nil {
				t.Fatal(err)
			}
			for _, want := range tc.want {
				if !strings.Contains(string(report), want) {
					t.Errorf("report lacks %q:\n%s", want, report)
				}
			}
			if !tc.completed {
				inspected, err := exec.Command(processCLI(t), "inspect", "--state-root", r.root, "--campaign", "campaign-1").CombinedOutput()
				var inspection struct {
					Summary string `json:"failure_summary"`
				}
				if err != nil || json.Unmarshal(inspected, &inspection) != nil || !strings.Contains(inspection.Summary, tc.want[0]) {
					t.Fatalf("inspection does not name the cause: %s %v", inspected, err)
				}
			}
		})
	}
}
