BUILD_DIR ?= $(CURDIR)/build
PORT ?= 8787
UPSTREAM_PORT ?= 8788
V2_RESULTS_DIR ?= results/u1-$(shell date -u +%Y%m%dT%H%M%SZ)
RESULTS_DIR ?= results/m6-$(shell date -u +%Y%m%dT%H%M%SZ)

.PHONY: build test run demo demo-v2 demo-v2-check asan security-test fault-test trace-test recovery-test experiments benchmark-v2 interoperability-test registry-test
build:
	cmake -S . -B "$(BUILD_DIR)" -DCMAKE_BUILD_TYPE=Debug
	cmake --build "$(BUILD_DIR)" --parallel

test: build
	ctest --test-dir "$(BUILD_DIR)" --output-on-failure

run: build
	"$(BUILD_DIR)/mcpguard" "$(PORT)" "$(UPSTREAM_PORT)" $(if $(strip $(OPERATIONS_PORT)),"$(OPERATIONS_PORT)")

demo: build
	PYTHONDONTWRITEBYTECODE=1 python3 tests/integration/m1.py "$(BUILD_DIR)/mcpguard" --demo

.PHONY: web-check web-build live
web-check:
	@command -v node >/dev/null && command -v npm >/dev/null || { \
	    echo '找不到 node 或 npm。请在 WSL 中启用 Node 22.21.1（含 npm），再执行 make web-check。详见 docs/course-environment.md。' >&2; exit 1; }
	@node web-admin/check-env.mjs

web-build: web-check
	npm --prefix web-admin run build
	@for asset in index.html assets/main.js assets/main.css; do \
	    test -s "web-admin/dist/$$asset" || { echo "控制台缺少 $$asset，请检查 web-admin/vite.config.ts 并重新执行 make web-build。" >&2; exit 1; }; done

demo-v2: web-build build
	python3 -B -m tools.demo_v2 --gateway "$(BUILD_DIR)/mcpguard" $(DEMO_V2_MODE)

demo-v2-check: DEMO_V2_MODE := --check
demo-v2-check: demo-v2

live: web-build build
	python3 -B -m tools.live --gateway "$(BUILD_DIR)/mcpguard" $(LIVE_ARGS)

security-test: build
	ctest --test-dir "$(BUILD_DIR)" --output-on-failure -R '^m3\.'

fault-test: build
	ctest --test-dir "$(BUILD_DIR)" --output-on-failure -R '^m4\.'

trace-test: build
	ctest --test-dir "$(BUILD_DIR)" --output-on-failure -R '^m5\.'

recovery-test: build
	ctest --test-dir "$(BUILD_DIR)" --output-on-failure -R '^m6\.recovery$$'

experiments: build
	PYTHONDONTWRITEBYTECODE=1 python3 tests/integration/m6_experiments.py "$(BUILD_DIR)/mcpguard" --output "$(RESULTS_DIR)"

benchmark-v2: build
	PYTHONDONTWRITEBYTECODE=1 python3 tests/integration/u1_benchmark.py "$(BUILD_DIR)/mcpguard" --baseline "$(U0_BINARY)" --output "$(V2_RESULTS_DIR)"

interoperability-test: build
	ctest --test-dir "$(BUILD_DIR)" --output-on-failure -R '^u2\.'

registry-test: build
	ctest --test-dir "$(BUILD_DIR)" --output-on-failure -R '^u3\.'

asan:
	cmake -S . -B "$(BUILD_DIR)-asan" -DCMAKE_BUILD_TYPE=Debug -DMCPGUARD_SANITIZE=ON
	cmake --build "$(BUILD_DIR)-asan" --parallel
	ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1 ctest --test-dir "$(BUILD_DIR)-asan" --output-on-failure
