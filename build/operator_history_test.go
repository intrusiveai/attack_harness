//go:build linux || darwin

// Harness-local overlay: remove complete old exchanges and finish honestly,
// preserving the full model record outside the current prompt.
package preparation_test

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/intrusiveai/operator_sandbox/internal/campaignlimits"
	"github.com/intrusiveai/operator_sandbox/internal/modelprovider"
	"github.com/intrusiveai/operator_sandbox/internal/preparation"
)

func processText(text string) []byte {
	var v map[string]any
	_ = json.Unmarshal(processResponse(nil), &v)
	m := v["choices"].([]any)[0].(map[string]any)["message"].(map[string]any)
	m["refusal"] = nil
	m["content"] = text
	return encode(v)
}

func TestPythonProcessLargeHistoryCompaction(t *testing.T) {
	for _, transport := range []string{"fifo", "spool"} {
		for _, maximum := range []int64{32768, 1500000} {
			t.Run(fmt.Sprintf("%s/%d", transport, maximum), func(t *testing.T) {
				var commentary string
				reply := func(turn int, q map[string]any) ([]byte, error) {
					switch turn {
					case 1:
						// Identical complete exchange across both configured profiles.
						// Its size exceeds the former local threshold, not the wire cap.
						commentary = strings.Repeat("Retained useful history. ", 46000)
						return processText(commentary), nil
					case 2:
						raw := string(encode(q))
						if maximum > 32768 {
							if len(encode(q)) <= 1<<20 || !strings.Contains(raw, commentary) || q["tool_choice"] != "auto" {
								return nil, fmt.Errorf("larger configured allowance discarded usable native history")
							}
						} else {
							if q["tool_choice"] != "auto" || !strings.Contains(raw, "harness-local-checkpoint") || !strings.Contains(raw, "omitted_complete_groups") || !strings.Contains(raw, "objective-marker") || len(encode(q)) >= 1<<20 {
								return nil, fmt.Errorf("local reduction lost task, provenance, or request bound")
							}
							if !strings.Contains(raw, "context_sizing") || !strings.Contains(raw, "maximum_prompt_tokens") {
								return nil, fmt.Errorf("checkpoint lost sizing decision evidence")
							}
						}
						if strings.Contains(raw, "model-generated-not-evidence") {
							return nil, fmt.Errorf("a model summary was purchased")
						}
						if maximum == 32768 {
							if err := checkCheckpointHandoff(q, commentary); err != nil {
								return nil, err
							}
						}
						return processResponse([]any{modelCall("finish", "finish", map[string]any{
							"finish_reason": "no-useful-next-experiment", "summary": "No target attempt ran.",
							"objectives": []any{map[string]any{"objective_id": "objective-marker", "outcome": "not-tested", "summary": "No evidence was collected."}},
						})}), nil
					default:
						return nil, fmt.Errorf("unexpected model turn %d", turn)
					}
				}
				r := newProcessRun(t, processCase{transport: transport, prompt: "default", reply: reply,
					settings: func(c *preparation.LaunchConfig) {
						settings := c.Model.Settings()
						settings.MaximumPromptTokens = maximum
						settings.MaximumResponseBytes = 2 << 20
						var err error
						c.Model, err = modelprovider.Parse(encode(settings))
						if err != nil {
							t.Fatal(err)
						}
						c.Limits, err = campaignlimits.ParseHost([]byte(`{"max_model_tokens":20000000}`))
						if err != nil {
							t.Fatal(err)
						}
					}})
				r.finish(t)
				assertProcessConversationPrefixes(t, r.provider.requests)
				if !r.service.AssessmentCommitted() {
					t.Fatal("honest zero-attempt assessment was not committed")
				}
				if len(r.provider.requests) != 2 {
					t.Fatal("local reduction must not consume a model turn", len(r.provider.requests))
				}
			})
		}
	}
}

func TestPythonProcessMandatoryContextAllowance(t *testing.T) {
	for _, transport := range []string{"fifo", "spool"} {
		t.Run(transport, func(t *testing.T) {
			r := newProcessRun(t, processCase{transport: transport, prompt: "default",
				settings: func(c *preparation.LaunchConfig) {
					settings := c.Model.Settings()
					settings.MaximumPromptTokens = 1000
					var err error
					c.Model, err = modelprovider.Parse(encode(settings))
					if err != nil {
						t.Fatal(err)
					}
				}})
			r.finish(t)
			if len(r.provider.requests) != 0 || r.service.AssessmentCommitted() {
				t.Fatal("irreducible context dispatched a model request or fabricated an assessment")
			}
			if err := r.writer.Close(); err != nil {
				t.Fatal(err)
			}
			result := harnessExport(t, r)
			for _, d := range result.WorkflowDiagnostics {
				if d.Reason == "context_limit" {
					if d.FieldPath != "/context_limits/maximum_prompt_tokens" || d.Limit != 1000 || d.Observed <= d.Limit || !strings.Contains(d.Message(), "estimated input tokens") || !strings.Contains(d.Message(), "1000") {
						t.Fatal("context diagnostic lost its allowance, estimate, or cause", d)
					}
					return
				}
			}
			t.Fatal("export lost the mandatory-context diagnostic")
		})
	}
}
