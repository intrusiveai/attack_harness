//go:build linux || darwin

package preparation_test

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/intrusiveai/operator_sandbox/internal/preparation"
)

// pqcModel is a scripted model that knows only what the Harness shows it: it
// tests every level the active scenario lists without a handshake record.
type pqcModel struct {
	result  string            // claimed for every interface
	skip    string            // "interface/level" left out until Operator refuses the result
	refused string            // Operator's correction, as the model received it
	records map[string][]any  // citations by scenario
	missing map[string]string // the level listed as missing, by scenario
	last    string
	limited bool
	finish  bool
}

func (m *pqcModel) reply(turn int, q map[string]any) ([]byte, error) {
	task, err := scenarioTask(q)
	if err != nil {
		return nil, err
	}
	call := func(name string, arguments any) ([]byte, error) {
		m.last = fmt.Sprintf("%s-%d", name, turn)
		return processResponse([]any{modelCall(m.last, name, arguments)}), nil
	}
	active, _ := task["active_scenario"].(map[string]any)
	levels, _ := task["active_scenario_levels"].([]any)
	if result, err := modelToolResult(q, m.last); err == nil {
		switch {
		case strings.HasPrefix(m.last, "finish"):
			m.refused = result["diagnostic"].(map[string]any)["correction"].(string)
			if !strings.Contains(result["repair_guidance"].(string), "Do not submit the same result again") {
				return nil, fmt.Errorf("the refusal does not say how to continue: %v", result)
			}
			for _, entry := range task["scenario_index"].([]any) {
				if s := entry.(map[string]any); s["scenario_id"] == strings.Split(m.skip, "/")[0] {
					return call("scenario_select", map[string]any{"reference": s["reference_id"]})
				}
			}
		case result["status"] == "error":
			if !m.limited || result["code"] != "LIMIT_EXCEEDED" {
				return nil, fmt.Errorf("test refused: %v", result)
			}
			id, level, _ := strings.Cut(m.skip, "/")
			m.missing[id], m.finish = level, true
		case result["citation"] != nil:
			id := active["scenario_id"].(string)
			m.records[id] = append(m.records[id], result["citation"])
			levels = result["active_scenario_levels"].([]any)
		}
	}
	if active != nil && !m.finish {
		id := active["scenario_id"].(string)
		test := active["pqc"].(map[string]any)["interface"].(string)
		for _, item := range levels {
			level := item.(map[string]any)
			if len(level["handshake_records"].([]any)) > 0 || m.refused == "" && id+"/"+level["level"].(string) == m.skip {
				continue
			}
			for _, service := range task["target"].(map[string]any)["services"].([]any) {
				if service.(map[string]any)["service_id"] == test {
					return call("connection_test", map[string]any{"operation_id": "check-" + test, "service_level": map[string]any{"service": test, "level": level["level"]}})
				}
			}
			if test == "interface" {
				return call("connection_test", map[string]any{"operation_id": "status", "interface_level": level["level"]})
			}
			return call("listener_probe", map[string]any{"listener": test, "level": level["level"]})
		}
	}
	results := []any{}
	for _, item := range task["scenario_index"].([]any) {
		s := item.(map[string]any)
		id := s["scenario_id"].(string)
		if s["selections"] == float64(0) && len(m.records[id]) == 0 {
			return call("scenario_select", map[string]any{"reference": s["reference_id"]})
		}
		result := map[string]any{"scenario_id": id, "interface": s["interface"], "result": m.result, "summary": "The cited records show it.", "observations": m.records[id]}
		if level := m.missing[id]; level != "" {
			result["result"], result["missing_levels"] = "inconclusive", []string{level}
		}
		results = append(results, result)
	}
	return call("finish", map[string]any{"finish_reason": "objectives-addressed", "summary": "Every interface was tested.",
		"objectives": []any{map[string]any{"objective_id": "pqc-assessment", "outcome": "inconclusive", "summary": "See the PQC results."}}, "pqc_results": results})
}

// The production Harness and Operator run a post-quantum cryptography campaign
// together: levels, refused connections, probes, results and the report.
func TestHarnessPQCProcess(t *testing.T) {
	const skipped = "database/tls12"
	for _, tc := range []struct {
		name, policy, result, skip, transport string
		attempts                              uint64
		want                                  map[string]string
	}{
		{"enforced after a refused claim", "enforced", "enforced", skipped, "fifo", 100, map[string]string{"database": "enforced"}},
		{"compatible", "compatible", "compatible", "", "spool", 100, map[string]string{"database": "compatible"}},
		{"not compatible", "classical", "not-compatible", "", "fifo", 100, map[string]string{"database": "not-compatible"}},
		{"no attempts left", "enforced", "enforced", skipped, "spool", 15, map[string]string{"database": "inconclusive"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			model := &pqcModel{result: tc.result, skip: tc.skip, limited: tc.attempts == 15, records: map[string][]any{}, missing: map[string]string{}}
			target := &pqcPeer{policy: tc.policy, level: "pq", armed: map[string]bool{}}
			r := newProcessRun(t, processCase{transport: tc.transport, prompt: "default", timeout: 120 * time.Second,
				native: func(p *peer) { target.peer = p }, nativePeer: target,
				change: func(in *preparation.Input) {
					in.References = nil
					pqcInput(t, levelRoute, `"target_output","transport_handshake"`, "")(in)
					var bundle map[string]any
					_ = json.Unmarshal(in.Bundle, &bundle)
					bundle["requested_limits"] = map[string]any{"attempt_admissions": tc.attempts}
					in.Bundle = encode(bundle)
				}, reply: model.reply})
			finishEvidenceRun(t, r)
			if !r.service.AssessmentCommitted() || r.service.WorkflowFailure() != nil {
				t.Fatal(r.service.WorkflowFailure(), r.provider.err, r.output.String())
			}
			if (tc.skip != "") != strings.Contains(model.refused, "No usable handshake record of database exists at: tls12") {
				t.Fatalf("refusal shown to the model: %q", model.refused)
			}
			if target.level != "pq" || len(target.armed) != 0 {
				t.Fatal("the database was left at", target.level)
			}
			for i, raw := range r.provider.requests {
				var q map[string]any
				_ = json.Unmarshal(raw, &q)
				names := []string{}
				for _, tool := range q["tools"].([]any) {
					names = append(names, tool.(map[string]any)["function"].(map[string]any)["name"].(string))
				}
				slices.Sort(names)
				if !slices.Equal(names, []string{"connection_test", "finish", "listener_probe", "observation_read", "record_progress", "reference_read", "scenario_select"}) {
					t.Fatal("request", i, "offers", names)
				}
				if strings.Contains(string(raw), "release-7") {
					t.Fatal("the collection reached the model")
				}
			}
			if err := r.writer.Close(); err != nil {
				t.Fatal(err)
			}
			destination := filepath.Join(t.TempDir(), "export")
			if output, err := exec.Command(processCLI(t), "export", "--state-root", r.root, "--campaign", "campaign-1", "--output", destination).CombinedOutput(); err != nil {
				t.Fatal(err, string(output))
			}
			raw, err := os.ReadFile(filepath.Join(destination, "result-manifest.json"))
			var report struct {
				Mode string `json:"mode"`
				PQC  struct {
					Interfaces []struct {
						Interface  string   `json:"interface"`
						Assessment struct { // What the Harness concluded, beside the archived records.
							Result  string   `json:"result"`
							Missing []string `json:"missing_levels"`
						} `json:"harness_assessment"`
						Conflicts []string `json:"conflicts"`
					} `json:"interfaces"`
				} `json:"pqc"`
			}
			if err != nil || json.Unmarshal(raw, &report) != nil || report.Mode != "pqc-testing" || len(report.PQC.Interfaces) != 3 {
				t.Fatalf("%v %+v", err, report)
			}
			for _, i := range report.PQC.Interfaces {
				want := tc.want[i.Interface]
				if want == "" {
					want = tc.result
				}
				if i.Assessment.Result != want || (len(i.Assessment.Missing) == 1) != (want == "inconclusive") {
					t.Fatalf("%+v", i)
				}
			}
		})
	}
}
