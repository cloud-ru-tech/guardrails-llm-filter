package app_test

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/cloud-ru-tech/guardrails-llm-filter/internal/app"
	"github.com/cloud-ru-tech/guardrails-llm-filter/internal/config"
)

func freeTCPPort(t *testing.T) int {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	require.NoError(t, err)
	port := lis.Addr().(*net.TCPAddr).Port
	require.NoError(t, lis.Close())
	return port
}

func testScanOnlyConfig(t *testing.T) *config.Config {
	t.Helper()
	cfg, err := config.Load()
	require.NoError(t, err)

	cfg.ListenAddr = fmt.Sprintf("127.0.0.1:%d", freeTCPPort(t))
	cfg.GRPCAddr = fmt.Sprintf("127.0.0.1:%d", freeTCPPort(t))
	cfg.API.Addr = fmt.Sprintf("127.0.0.1:%d", freeTCPPort(t))
	cfg.MetricsPort = freeTCPPort(t)
	cfg.UI.Enabled = false
	cfg.Guardrails.SettingsRefreshInterval = 0
	cfg.Guardrails.RulesRefreshInterval = 0
	cfg.GuardrailsRules.RegexRulesFile = "../../configs/guardrails_regex_rules.yaml"
	cfg.GuardrailsRules.GitleaksRegexRulesFile = "../../configs/guardrails_regex_rules.gitleaks.generated.yaml"
	return cfg
}

func TestGatewayPanicsWithoutUpstreamByDefault(t *testing.T) {
	cfg := testScanOnlyConfig(t)
	require.True(t, cfg.Upstream.Required)
	require.Empty(t, cfg.Upstream.BaseURL)
	require.Empty(t, cfg.Upstream.PathBaseURLs)

	application := app.New(cfg)
	assert.PanicsWithError(t,
		"no upstream configured: set GUARDRAILS_UPSTREAM_BASE_URL or GUARDRAILS_UPSTREAM_PATH_BASE_URLS (or GUARDRAILS_UPSTREAM_REQUIRED=false for scan-only mode)",
		func() { _ = application.Gateway() },
	)
}

func TestScanOnlyModeLifecycle(t *testing.T) {
	cfg := testScanOnlyConfig(t)
	cfg.Upstream.Required = false

	application := app.New(cfg)
	require.NoError(t, application.Start(context.Background()))

	stopped := false
	t.Cleanup(func() {
		if !stopped {
			_ = application.Stop()
		}
	})

	client := &http.Client{Timeout: 2 * time.Second}
	gatewayBase := "http://" + cfg.ListenAddr
	apiBase := "http://" + cfg.API.Addr

	// Wait until both HTTP listeners accept connections.
	require.Eventually(t, func() bool {
		resp, err := client.Get(gatewayBase + "/readyz")
		if err != nil {
			return false
		}
		_ = resp.Body.Close()
		return resp.StatusCode == http.StatusOK
	}, 3*time.Second, 25*time.Millisecond, "gateway /readyz should respond 200")

	require.Eventually(t, func() bool {
		resp, err := client.Get(apiBase + "/v1/health")
		if err != nil {
			return false
		}
		_ = resp.Body.Close()
		return resp.StatusCode == http.StatusOK
	}, 3*time.Second, 25*time.Millisecond, "management /v1/health should respond 200")

	// Liveness probe stays alive on the data-plane port.
	healthzResp, err := client.Get(gatewayBase + "/healthz")
	require.NoError(t, err)
	healthzBody, err := io.ReadAll(healthzResp.Body)
	require.NoError(t, err)
	require.NoError(t, healthzResp.Body.Close())
	assert.Equal(t, http.StatusOK, healthzResp.StatusCode)
	assert.Equal(t, "ok", string(healthzBody))

	// Proxy traffic gets 502 upstream not configured.
	proxyResp, err := client.Post(
		gatewayBase+"/v1/chat/completions",
		"application/json",
		strings.NewReader(`{"model":"test","messages":[{"role":"user","content":"hello"}]}`),
	)
	require.NoError(t, err)
	proxyBody, err := io.ReadAll(proxyResp.Body)
	require.NoError(t, err)
	require.NoError(t, proxyResp.Body.Close())
	assert.Equal(t, http.StatusBadGateway, proxyResp.StatusCode)
	assert.Contains(t, string(proxyBody), "upstream not configured")

	// Management /v1/scan works without an upstream URL.
	scanResp, err := client.Post(
		apiBase+"/v1/scan",
		"application/json",
		strings.NewReader(`{"text":"contact alice@example.com"}`),
	)
	require.NoError(t, err)
	scanBody, err := io.ReadAll(scanResp.Body)
	require.NoError(t, err)
	require.NoError(t, scanResp.Body.Close())
	assert.Equal(t, http.StatusOK, scanResp.StatusCode)
	var scanOut struct {
		MaskedTexts []string `json:"masked_texts"`
	}
	require.NoError(t, json.Unmarshal(scanBody, &scanOut))
	require.Len(t, scanOut.MaskedTexts, 1)
	assert.NotContains(t, scanOut.MaskedTexts[0], "alice@example.com")
	assert.Contains(t, scanOut.MaskedTexts[0], "EMAIL")

	// Shutdown completes cleanly without panic.
	require.NoError(t, application.Stop())
	stopped = true
}
