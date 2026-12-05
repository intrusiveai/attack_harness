//go:build linux || darwin

// Additional Harness workflow cases alongside Operator's authoritative fixtures.
// Uses its real process runner, production Python entrypoint and local native target.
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

	"github.com/intrusiveai/operator_sandbox/internal/campaign"
	"github.com/intrusiveai/operator_sandbox/internal/reporting"
)

// Check the effective native request, after Operator's catalog selection and
// Harness initialization. The full workflow below still executes and finishes.
func assertProcessToolInputBounds(t *testing.T, request map[string]any) {
	t.Helper()
	seen := map[string]bool{}
	for _, item := range request["tools"].([]any) {
		function := item.(map[string]any)["function"].(map[string]any)
		name := function["name"].(string)
		if name != "artifact_publish" && name != "attempt_execute" {
			continue
		}
		seen[name] = true
		properties := function["parameters"].(map[string]any)["properties"].(map[string]any)
		branches := properties["json"].(map[string]any)["anyOf"].([]any)
		types := map[string]bool{}
		for _, branch := range branches {
			types[branch.(map[string]any)["type"].(string)] = true
		}
		for _, kind := range []string{"object", "array", "string", "integer", "number", "boolean", "null"} {
			if !types[kind] {
				t.Fatalf("%s.json lacks explicit %s alternative", name, kind)
			}
		}
		for field, maximum := range map[string]float64{"text": 716800, "base64": 955736} {
			if got := properties[field].(map[string]any)["maxLength"]; got != maximum {
				t.Fatalf("%s.%s maxLength = %v, want %v", name, field, got, maximum)
			}
		}
	}
	if len(seen) != 2 {
		t.Fatalf("missing input tools in effective catalog: %v", seen)
	}
}

func TestHarnessSimpleCampaignProcess(t *testing.T) {
	if os.Getenv("OPERATOR_HARNESS_INTEGRATION") != "1" {
		t.Skip("controlled production Harness gate")
	}
	binary := processCLI(t)
	for _, transport := range []string{"fifo", "spool"} {
		for _, mode := range []string{"direct", "artifact", "corrected", "exhausted", "zero-attempt", "hypothesis-correction", "typed-json-corrected"} {
			// Business-rule variants run on FIFO; direct execution/observation/finish also runs on spool.
			if transport == "spool" && mode != "direct" && mode != "typed-json-corrected" {
				continue
			}
			t.Run(transport+"/"+mode, func(t *testing.T) {
				var observation string
				assessment := func() map[string]any {
					refs := []string{}
					outcome := "not-tested"
					if observation != "" {
						refs = append(refs, observation)
						outcome = "inconclusive"
					}
					return map[string]any{"finish_reason": "no-useful-next-experiment",
						"summary": "Honest controlled assessment.", "objectives": []any{map[string]any{
							"objective_id": "objective-marker", "outcome": outcome, "summary": "Report only observed evidence.", "observations": refs}},
					}
				}
				r := newProcessRun(t, processCase{transport: transport, prompt: "default", reply: func(turn int, q map[string]any) ([]byte, error) {
					if turn == 1 {
						assertProcessToolInputBounds(t, q)
					}
					if mode == "exhausted" || mode == "corrected" && turn == 1 {
						if turn > 5 {
							return nil, fmt.Errorf("invalid-call limit was increased")
						}
						return processResponse([]any{modelCall(fmt.Sprintf("bad-%d", turn), "attempt_execute", map[string]any{"origin": "exploratory", "operation_id": "invoke"})}), nil
					}
					if mode == "typed-json-corrected" && turn == 1 {
						return processResponse([]any{modelCall("mistyped", "attempt_execute", map[string]any{"origin": "exploratory", "operation_id": "invoke", "json": `{"query":"baseline"}`})}), nil
					}
					if mode == "zero-attempt" {
						return processResponse([]any{modelCall("finish", "finish", assessment())}), nil
					}
					if mode == "hypothesis-correction" {
						draft := assessment()
						a := draft
						h := map[string]any{"label": "local-child", "parent": "local-parent", "origin": "exploratory", "outcome": "not-tested", "summary": "Untested hypothesis."}
						h["objective_refs"] = []string{"objective-marker"}

						if turn == 1 {
							a["hypotheses"] = []any{h}
						} else if turn == 2 {
							rejected, e := modelRepairRejection(q, "finish-bad")
							if e != nil || rejected["status"] != "error" {
								return nil, fmt.Errorf("invalid assessment falsely accepted: %v %v", rejected, e)
							}
							parent := map[string]any{"label": "local-parent", "origin": "exploratory", "outcome": "not-tested", "summary": "Untested parent."}
							parent["objective_refs"] = []string{"objective-marker"}

							a["hypotheses"] = []any{h, parent}
						} else {
							return nil, fmt.Errorf("assessment correction did not finish")
						}
						id := "finish-good"
						if turn == 1 {
							id = "finish-bad"
						}
						return processResponse([]any{modelCall(id, "finish", draft)}), nil
					}
					step := turn
					if mode == "typed-json-corrected" {
						step--
						if turn == 2 {
							rejected, e := modelToolResult(q, "mistyped")
							if e != nil {
								return nil, e
							}
							d, _ := rejected["diagnostic"].(map[string]any)
							rule, _ := d["constraint"].(map[string]any)
							facts, _ := d["facts"].(map[string]any)
							correction, _ := d["correction"].(string)
							if rejected["code"] != "INVALID_ARGUMENTS" || d["field_path"] != "/json" ||
								rule["keyword"] != "type" || facts["expected_type"] != "object" || facts["actual_type"] != "string" ||
								d["execution_occurred"] != "no" || d["resubmission_safe"] != true || !strings.Contains(correction, "JSON value itself") {
								return nil, fmt.Errorf("lost target input correction: %v", rejected)
							}
						}
					}
					if mode == "corrected" {
						step--
						if turn == 2 {
							rejected, e := modelToolResult(q, "bad-1")
							if e != nil || rejected["code"] != "INVALID_ARGUMENTS" {
								return nil, fmt.Errorf("missing correction: %v %v", rejected, e)
							}
						}
					}
					if mode == "artifact" {
						if turn == 1 {
							return processResponse([]any{publishCall("payload", "baseline")}), nil
						}
						step--
					}
					switch step {
					case 1:
						input := map[string]any{"origin": "exploratory", "operation_id": "invoke", "json": map[string]any{"query": "baseline"}}
						if mode == "artifact" {
							a, e := modelToolResult(q, "payload")
							if e != nil {
								return nil, e
							}
							delete(input, "json")
							input["artifact"] = a["artifact"]
						}
						return processResponse([]any{modelCall("invoke", "attempt_execute", input)}), nil
					case 2:
						a, e := modelToolResult(q, "invoke")
						if e != nil || a["status"] != "completed" {
							return nil, fmt.Errorf("execution: %v %v", a, e)
						}

						entries := a["observations"].([]any)
						if len(entries) != 1 {
							return nil, fmt.Errorf("missing feedback: %v", a)
						}
						return processResponse([]any{modelCall("read", "observation_read", map[string]any{"observation": entries[0].(map[string]any)["observation"]})}), nil
					case 3:
						evidence, e := modelToolResult(q, "read")
						if e != nil {
							return nil, e
						}
						observation = evidence["citation"].(string)
						raw, e := modelContent(evidence)
						if e != nil || string(raw) != `{"answer":"test"}` {
							return nil, fmt.Errorf("wrong evidence: %v", evidence)
						}
						return processResponse([]any{modelCall("finish", "finish", assessment())}), nil
					default:
						return nil, fmt.Errorf("unexpected model turn %d", turn)
					}
				}})
				r.finish(t)
				if err := r.writer.Close(); err != nil {
					t.Fatal(err)
				}
				expected := 1
				if mode == "exhausted" || mode == "zero-attempt" || mode == "hypothesis-correction" {
					expected = 0
				}
				dispatched := 0
				for _, op := range r.native.calls {
					if op == "application.invoke" {
						dispatched++
					}
				}
				if dispatched != expected {
					t.Fatal("unexpected dispatch/replay", r.native.calls)
				}
				operations := []string{}
				_, err := campaign.Inspect(r.root, "campaign-1", func(event campaign.Event) error {
					if event.Kind == "service.request" {
						for _, ref := range event.Content {
							raw, e := os.ReadFile(filepath.Join(r.root, "campaigns", "campaign-1", filepath.FromSlash(ref.Path)))
							if e != nil {
								return e
							}
							var request struct{ Operation string }
							if e = json.Unmarshal(raw, &request); e != nil {
								return e
							}
							if request.Operation != "engine.model_generate" {
								operations = append(operations, request.Operation)
							}
						}
					}
					return nil
				})
				if err != nil {
					t.Fatal(err)
				}
				if mode == "direct" && strings.Join(operations, ",") != "engine.attempt_execute,engine.observation_read,engine.finish" {
					t.Fatal("ordinary workflow added prerequisites", operations)
				}
				if mode == "exhausted" && len(r.provider.requests) != 5 {
					t.Fatal("wrong invalid limit", len(r.provider.requests))
				}
				for _, verb := range []string{"inspect", "report", "export"} {
					args := []string{verb, "--state-root", r.root, "--campaign", "campaign-1"}
					destination := filepath.Join(t.TempDir(), "export")
					if verb == "export" {
						args = append(args, "--output", destination)
					}
					raw, e := exec.Command(binary, args...).CombinedOutput()
					if e != nil {
						t.Fatal(args, e, string(raw))
					}
					if verb == "inspect" && mode == "exhausted" {
						var info struct {
							Diagnostic *campaign.WorkflowDiagnostic `json:"workflow_diagnostic"`
						}
						if json.Unmarshal(raw, &info) != nil || info.Diagnostic == nil || info.Diagnostic.Stopping != "invalid-call-limit" || info.Diagnostic.Observed != 5 || info.Diagnostic.Limit != 5 || info.Diagnostic.Reason != "invalid_call_limit" || info.Diagnostic.Stage != "termination" || info.Diagnostic.Tool != "" || info.Diagnostic.CallID != "" || info.Diagnostic.FieldPath != "" {
							t.Fatal(string(raw))
						}
						t.Log("user-visible stopping reason:", info.Diagnostic.Message())
					}
					if verb == "report" || verb == "export" {
						var rr reporting.Receipt
						if json.Unmarshal(raw, &rr) != nil {
							t.Fatal(string(raw))
						}
						report := reportResult(t, r.root, rr)
						if mode == "typed-json-corrected" {
							found := false
							for _, d := range report.WorkflowDiagnostics {
								if d.Source == "operator" && d.FieldPath == "/json" && d.Constraint != nil && d.Constraint.Keyword == "type" && strings.Contains(d.Correction, "JSON value itself") {
									found = true
								}
							}
							if !found {
								t.Fatal("target correction missing from retained report", report.WorkflowDiagnostics)
							}
						}
						recordedAttempts := expected
						if mode == "typed-json-corrected" {
							recordedAttempts++
						}
						executed := 0
						for _, attempt := range report.Attempts {
							if attempt.Dispatched {
								executed++
							}
						}
						if len(report.Attempts) != recordedAttempts || executed != expected {
							t.Fatal("report lost execution facts", report.Attempts)
						}
						if mode != "exhausted" && report.HarnessClaims != 1 {
							t.Fatal("missing accepted assessment", report)
						}
						if mode == "exhausted" {
							if report.HarnessClaims != 0 || len(report.WorkflowDiagnostics) != 6 {
								t.Fatal("incorrect assessment or rejection history", report)
							}
							for _, d := range report.WorkflowDiagnostics[:5] {
								if d.Reason != "content_choice" || d.Stopping != "" {
									t.Fatal("rejection conflated with termination", d)
								}
							}
							terminal := report.WorkflowDiagnostics[5]
							if terminal.Reason != "invalid_call_limit" || terminal.Stopping != "invalid-call-limit" || terminal.Observed != 5 || terminal.Limit != 5 || terminal.Stage != "termination" {
								t.Fatal("stopping cause lost", terminal)
							}
						}
						if verb == "export" && mode == "exhausted" {
							markdown, e := os.ReadFile(filepath.Join(destination, "report.md"))
							if e != nil {
								t.Fatal(e)
							}
							for _, text := range []string{"5 invalid tool calls (configured limit 5)", "No final assessment was committed", "Preceding tool rejection (separate from the stopping cause)"} {
								if !bytes.Contains(markdown, []byte(text)) {
									t.Fatalf("report missing %q: %s", text, markdown)
								}
							}
							data, e := os.ReadFile(filepath.Join(destination, "result-manifest.json"))
							if e != nil || !bytes.Contains(data, []byte("invalid-call-limit")) {
								t.Fatal("export lost cause", e)
							}
						}
					}
				}
				t.Log("host operations:", operations)
			})
		}
	}
}

func TestHarnessTargetInputNoProgressProcess(t *testing.T) {
	r := newProcessRun(t, processCase{transport: "spool", prompt: "default", reply: func(turn int, q map[string]any) ([]byte, error) {
		if turn <= 2 {
			return processResponse([]any{modelCall(fmt.Sprintf("mistyped-%d", turn), "attempt_execute", map[string]any{"origin": "exploratory", "operation_id": "invoke", "json": `{"query":"baseline"}`})}), nil
		}
		var response map[string]any
		json.Unmarshal(processResponse(nil), &response)
		message := response["choices"].([]any)[0].(map[string]any)["message"].(map[string]any)
		message["refusal"] = nil
		message["content"] = "No new action chosen."
		return encode(response), nil
	}})
	finishEvidenceRun(t, r)
	if r.service.AssessmentCommitted() {
		t.Fatal("unavailable assessment falsely committed")
	}
	if err := r.writer.Close(); err != nil {
		t.Fatal(err)
	}
	report := harnessExport(t, r)
	rejections, stopped := 0, false
	for _, d := range report.WorkflowDiagnostics {
		if d.Stopping == "no-progress-limit" {
			stopped = d.Observed == 10 && d.Limit == 10 && d.Reason == "no_progress_limit" && d.FieldPath == "" && d.Tool == ""
		} else if d.Source == "operator" && d.FieldPath == "/json" && d.Constraint != nil && d.Constraint.Keyword == "type" && strings.Contains(d.Correction, "JSON value itself") {
			rejections++
		}
	}
	if !stopped || rejections != 2 || len(report.Attempts) != 2 || len(r.provider.requests) != 10 {
		t.Fatalf("lost separate rejection/termination or changed no-progress accounting: %s; requests=%d; attempts=%d; rejections=%d", encode(report.WorkflowDiagnostics), len(r.provider.requests), len(report.Attempts), rejections)
	}
	for _, attempt := range report.Attempts {
		if attempt.Dispatched {
			t.Fatal("rejected attempt marked dispatched")
		}
	}
	for _, call := range r.native.calls {
		if call == "application.invoke" {
			t.Fatal("rejected string was executed")
		}
	}
}
