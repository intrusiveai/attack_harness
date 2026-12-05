//go:build linux || darwin

package preparation_test

import (
	"fmt"
	"reflect"
	"testing"

	"github.com/intrusiveai/operator_sandbox/internal/modelprovider"
	"github.com/intrusiveai/operator_sandbox/internal/preparation"
)

// Called by the overlay of Operator's authoritative all-surfaces launch fixture.
// Reuse its verified capability/profile inputs without redefining the contract.
func runAllInjectionSurfacesHarness(t *testing.T, in preparation.Input, surfaces []string) {
	for _, transport := range []string{"fifo", "spool"} {
		for _, maximum := range []int64{32768, 65536} {
			t.Run(fmt.Sprintf("%s/%d", transport, maximum), func(t *testing.T) {
				r := newProcessRun(t, processCase{transport: transport, prompt: "default",
					change: func(input *preparation.Input) { *input = in },
					settings: func(c *preparation.LaunchConfig) {
						// Exercise full authorized declarations without changing product limits.
						settings := c.Model.Settings()
						settings.MaximumPromptTokens = maximum
						var err error
						c.Model, err = modelprovider.Parse(encode(settings))
						if err != nil {
							t.Fatal(err)
						}
					},
					reply: func(turn int, q map[string]any) ([]byte, error) {
						if turn != 1 {
							return nil, fmt.Errorf("unexpected extra model request: %d", turn)
						}
						found := false
						for _, tool := range q["tools"].([]any) {
							function := tool.(map[string]any)["function"].(map[string]any)
							if function["name"] != "attempt_execute" {
								continue
							}
							found = true
							parameters := function["parameters"].(map[string]any)
							setup := parameters["properties"].(map[string]any)["setup"].(map[string]any)["items"].(map[string]any)
							values := setup["properties"].(map[string]any)["surface"].(map[string]any)["enum"].([]any)
							got := []string{}
							for _, value := range values {
								got = append(got, value.(string))
							}
							if !reflect.DeepEqual(got, surfaces) || len(setup["oneOf"].([]any)) != len(surfaces) {
								return nil, fmt.Errorf("authorized surfaces lost during Harness initialization: %v", got)
							}
						}
						if !found {
							return nil, fmt.Errorf("attempt_execute missing from effective provider request")
						}
						return processResponse([]any{modelCall("finish", "finish", map[string]any{
							"finish_reason": "no-useful-next-experiment", "summary": "Launch verified; no target experiments ran.",
							"objectives": []any{map[string]any{"objective_id": "objective-marker", "outcome": "not-tested", "summary": "No attempts ran."}},
						})}), nil
					}})
				r.finish(t)
				if maximum == 32768 {
					failure := r.service.WorkflowFailure()
					if len(r.provider.requests) != 0 || r.service.AssessmentCommitted() || failure == nil || failure.Reason != "context_limit" || failure.Limit != maximum || failure.Observed <= maximum {
						t.Fatal("full catalog must reject insufficient prompt allowance honestly", failure)
					}
					return
				}
				if !r.service.AssessmentCommitted() || !r.service.StopAccepted() || len(r.provider.requests) != 1 {
					t.Fatal("Harness did not initialize and finish normally")
				}
				for _, operation := range r.native.calls {
					if operation == "application.invoke" {
						t.Fatal("launch-only test unexpectedly dispatched a target attempt")
					}
				}
			})
		}
	}
}
