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

demo-v2: build
	test -f web-admin/dist/index.html || npm --prefix web-admin run build
	python3 -B -m tools.demo_v2 --gateway "$(BUILD_DIR)/mcpguard" $(DEMO_V2_MODE)

demo-v2-check: DEMO_V2_MODE := --check
demo-v2-check: demo-v2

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
