cmake_minimum_required(VERSION 3.22)
project(MCPGuard VERSION 0.1.0 LANGUAGES C)
include(GNUInstallDirs)
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)
add_compile_options(-Wall -Wextra -Wpedantic -Wshadow -Wconversion)

option(MCPGUARD_SANITIZE "Enable ASan and UBSan" OFF)
option(MCPGUARD_EXPERIMENT_RAW_PATTERN "Build isolated pattern normalization ablation" OFF)
if(MCPGUARD_SANITIZE)
    add_compile_options(-fsanitize=address,undefined -fno-omit-frame-pointer)
    add_link_options(-fsanitize=address,undefined)
endif()

find_package(PkgConfig REQUIRED)
pkg_check_modules(EVENT REQUIRED IMPORTED_TARGET libevent)
pkg_check_modules(CURL REQUIRED IMPORTED_TARGET libcurl>=7.85)
pkg_check_modules(JSON REQUIRED IMPORTED_TARGET json-c>=0.15)
pkg_check_modules(PCRE2 REQUIRED IMPORTED_TARGET libpcre2-8)
pkg_check_modules(ICU REQUIRED IMPORTED_TARGET icu-uc)
pkg_check_modules(SQLITE REQUIRED IMPORTED_TARGET sqlite3>=3.35)
find_package(OpenSSL REQUIRED COMPONENTS Crypto)
find_package(Threads REQUIRED)

add_library(mcp_protocol STATIC src/mcp/protocol.c)
target_include_directories(mcp_protocol PUBLIC include)
target_link_libraries(mcp_protocol PUBLIC PkgConfig::JSON OpenSSL::Crypto)
add_library(mcp_security STATIC src/security/baseline.c src/security/fingerprint.c
    src/security/policy.c src/security/structure.c src/security/principal.c src/security/operation_ledger.c)
if(MCPGUARD_EXPERIMENT_RAW_PATTERN)
    target_compile_definitions(mcp_security PRIVATE MCPGUARD_EXPERIMENT_RAW_PATTERN=1)
endif()
target_link_libraries(mcp_security PUBLIC mcp_protocol PRIVATE PkgConfig::PCRE2 PkgConfig::ICU PkgConfig::SQLITE)
add_library(mcpguard_core OBJECT src/main.c src/net/http_input.c src/net/upstream.c src/net/upstream_dns.c src/net/sse.c src/net/proxy.c src/net/resilience.c src/fault/fault.c
    src/trace/context.c src/trace/sink.c src/trace/spool.c src/trace/groups.c src/net/stats.c src/mcp/legacy.c src/routing/config.c src/routing/reload.c src/routing/revocation.c src/routing/control_audit.c src/routing/admin_web.c
    src/routing/live_calls.c
    src/security/approval_worker.c src/mcp/mrtr.c src/mcp/param_headers.c src/mcp/subscriptions.c src/mcp/catalog_cursor.c)
target_link_libraries(mcpguard_core PUBLIC mcp_security PkgConfig::EVENT PkgConfig::CURL PkgConfig::SQLITE Threads::Threads)
add_executable(mcpguard src/routing/admin_experiments.c)
target_compile_definitions(mcpguard PRIVATE MCPGUARD_EXPERIMENT_SCRIPT="${CMAKE_CURRENT_SOURCE_DIR}/tools/admin_experiment.py")
target_link_libraries(mcpguard PRIVATE mcpguard_core)
set(MCPGUARD_LAB_DIR "${CMAKE_INSTALL_DATADIR}/mcpguard/lab")
add_executable(mcpguard_install src/routing/admin_experiments.c)
set_target_properties(mcpguard_install PROPERTIES OUTPUT_NAME mcpguard RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/install-bin")
target_compile_definitions(mcpguard_install PRIVATE MCPGUARD_EXPERIMENT_SCRIPT="${CMAKE_INSTALL_FULL_DATADIR}/mcpguard/lab/tools/admin_experiment.py")
target_link_libraries(mcpguard_install PRIVATE mcpguard_core)

install(TARGETS mcpguard_install RUNTIME DESTINATION "${CMAKE_INSTALL_BINDIR}" COMPONENT Runtime)
install(FILES CMakeLists.txt DESTINATION "${MCPGUARD_LAB_DIR}" COMPONENT Experiments)
# The allow-listed experiments import integration fixtures and hash the C source tree.
install(DIRECTORY src include DESTINATION "${MCPGUARD_LAB_DIR}" COMPONENT Experiments
    FILES_MATCHING PATTERN "*.c" PATTERN "*.h")
install(FILES tools/admin_experiment.py tools/course_probe.py tools/diagnosis_eval.py tools/fault_diagnosis.py tools/trace_report.py
    tools/v2_archive.py tools/v2_operations_experiment.py tools/v2_performance_experiment.py
    tools/v2_resilience_experiment.py tools/v2_security_experiment.py tools/v2_stream_experiment.py
    DESTINATION "${MCPGUARD_LAB_DIR}/tools" COMPONENT Experiments)
install(FILES agents/deterministic.py agents/diagnosis_workflow.py agents/recovery.py agents/replay.py
    DESTINATION "${MCPGUARD_LAB_DIR}/agents" COMPONENT Experiments)
install(FILES servers/documents.py servers/network_diagnostics.py servers/operations.py servers/telemetry.py
    DESTINATION "${MCPGUARD_LAB_DIR}/servers" COMPONENT Experiments)
set(experiment_fixtures m1 m2 m3 m4 u1_capacity u2_interop u3_approval_worker u3_config u3_fault_snapshot
    u3_multitool u3_policy_snapshot u3_registry u3_snapshot u4_secure_stream u6_diagnosis
    u7_diagnosis_workflow u9_diagnosis_holdout)
foreach(fixture IN LISTS experiment_fixtures)
    install(FILES "tests/integration/${fixture}.py" DESTINATION "${MCPGUARD_LAB_DIR}/tests/integration" COMPONENT Experiments)
endforeach()
install(FILES configs/security.json DESTINATION "${MCPGUARD_LAB_DIR}/configs" COMPONENT Experiments)

include(CTest)
if(BUILD_TESTING)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    add_executable(protocol_test tests/unit/protocol_test.c)
    target_link_libraries(protocol_test PRIVATE mcp_protocol)
    add_test(NAME m1.protocol COMMAND protocol_test)
    add_executable(json_members_test tests/unit/s3_json_members.c)
    target_link_libraries(json_members_test PRIVATE mcp_protocol)
    add_test(NAME s3.json_members COMMAND json_members_test)
    add_test(NAME s3.json_differential COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s3_json_differential.py" $<TARGET_FILE:json_members_test>)
    add_executable(http_input_test tests/unit/s3_http_input.c src/net/http_input.c)
    target_include_directories(http_input_test PRIVATE include)
    target_link_libraries(http_input_test PRIVATE PkgConfig::EVENT)
    add_test(NAME s3.http_input COMMAND http_input_test)
    add_test(NAME s3.http_loopback COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s3_http_input.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s3.http_loopback PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s3.schema_composition COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s3_schema_composition.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s3.schema_composition PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s4.disjoint_queue COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s4_disjoint_queue.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s4.disjoint_queue PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s4.tenant_budget COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s4_tenant_budget.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s4.tenant_budget PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_executable(request_lifecycle_test tests/unit/s5_request_lifecycle.c)
    target_include_directories(request_lifecycle_test PRIVATE include)
    add_test(NAME s5.lifecycle_model COMMAND request_lifecycle_test)
    add_test(NAME s5.lifecycle_loopback COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s5_lifecycle.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s5.lifecycle_loopback PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s5.catalog_epoch COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s5_catalog_epoch.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s5.catalog_epoch PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s6.tool_effect COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s6_tool_effect.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s6.tool_effect PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s6.operation_fence COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s6_operation_fence.py" $<TARGET_FILE:mcpguard>
        --gate $<TARGET_FILE:approval_test_gate>)
    set_tests_properties(s6.operation_fence PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s6.composed_scope COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s6_composed_scope.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s6.composed_scope PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s7.publication COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s7_publication.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s7.publication PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s8.diagnostic_spool COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s8_diagnostic_spool.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s8.diagnostic_spool PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s8.o7 COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s8_o7.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s8.o7 PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s9.downstream_pagination COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s9_downstream_pagination.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s9.downstream_pagination PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s9.subscription_coalescing COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s9_subscription_coalescing.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s9.subscription_coalescing PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s10.model_claims COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s10_model_claims.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s10.model_claims PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s10.role_workflow COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s10_role_workflow.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s10.role_workflow PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s11.late_write_permit COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s11_late_write_permit.py" $<TARGET_FILE:mcpguard>
        $<TARGET_FILE:approval_test_gate>)
    set_tests_properties(s11.late_write_permit PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s11.evidence_validators COMMAND ${Python3_EXECUTABLE} -m unittest discover
        -s tests/unit -p "s11_*test.py" -v)
    set_tests_properties(s11.evidence_validators PROPERTIES TIMEOUT 30
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l0.semantic_lifecycle COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l0_semantic_lifecycle.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l0.semantic_lifecycle PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l0.semantic_verifier COMMAND ${Python3_EXECUTABLE} -m unittest discover
        -s tests/unit -p "l0_*test.py" -v)
    set_tests_properties(l0.semantic_verifier PROPERTIES TIMEOUT 20
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l0.full_fault_window COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l0_full_fault_window.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l0.full_fault_window PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l2.catalog_branches COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l2_catalog_branches.py" $<TARGET_FILE:mcpguard>
        --gate $<TARGET_FILE:approval_test_gate>)
    set_tests_properties(l2.catalog_branches PROPERTIES TIMEOUT 75 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l2.catalog_refresh COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l2_catalog_refresh.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l2.catalog_refresh PROPERTIES TIMEOUT 60)
    add_test(NAME l2.catalog_freshness COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l2_catalog_freshness.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l2.catalog_freshness PROPERTIES TIMEOUT 30)
    add_library(l7_page_gate SHARED tests/integration/l7_page_gate.c)
    target_link_libraries(l7_page_gate PRIVATE PkgConfig::EVENT ${CMAKE_DL_LIBS})
    add_test(NAME l7.late_page COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l7_late_page.py" $<TARGET_FILE:mcpguard> $<TARGET_FILE:l7_page_gate>)
    set_tests_properties(l7.late_page PROPERTIES TIMEOUT 30)
    add_test(NAME l3.spool_stages COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l3_spool_stages.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l3.spool_stages PROPERTIES TIMEOUT 75 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l3.async_export COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l3_async_export.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l3.async_export PROPERTIES TIMEOUT 75)
    add_test(NAME l3.async_capacity COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l3_async_capacity.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l3.async_capacity PROPERTIES TIMEOUT 60)
    add_test(NAME l3.delivery_controls COMMAND ${Python3_EXECUTABLE} -B -m unittest discover
        -s tests/unit -p l3_paired_test.py -v)
    set_tests_properties(l3.delivery_controls PROPERTIES TIMEOUT 20 WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
    add_executable(r2_staging tests/unit/r2_staging.c src/trace/groups.c src/trace/spool.c
        src/trace/context.c src/trace/sink.c)
    target_include_directories(r2_staging PRIVATE src/trace)
    target_compile_options(r2_staging PRIVATE -UNDEBUG)
    target_link_libraries(r2_staging PRIVATE mcp_protocol PkgConfig::SQLITE PkgConfig::CURL Threads::Threads)
    add_test(NAME r2.staging COMMAND r2_staging)
    add_test(NAME r2.accounting COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/r2_accounting.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(r2.accounting PROPERTIES TIMEOUT 65)
    add_test(NAME r3.adaptive_admission COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/r3_admission.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(r3.adaptive_admission PROPERTIES TIMEOUT 70)
    add_test(NAME r4.wire_budget COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/r4_wire.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(r4.wire_budget PROPERTIES TIMEOUT 45)
    add_test(NAME r5.sampling COMMAND ${Python3_EXECUTABLE} -B -m unittest discover
        -s tests/unit -p "r5_*test.py" -v)
    set_tests_properties(r5.sampling PROPERTIES TIMEOUT 45 WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
    add_test(NAME r7.attribution COMMAND ${Python3_EXECUTABLE} -B -m unittest discover
        -s tests/unit -p "r7_*test.py" -v)
    set_tests_properties(r7.attribution PROPERTIES TIMEOUT 45 WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
    add_test(NAME r8.scoring COMMAND ${Python3_EXECUTABLE} -I -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/r8_scoring_test.py" -v)
    set_tests_properties(r8.scoring PROPERTIES TIMEOUT 45)
    add_test(NAME l3.spool_fallback COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l3_fallback.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l3.spool_fallback PROPERTIES TIMEOUT 45)
    add_test(NAME l4.boundary COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l4_boundary.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l4.boundary PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l4.decision_sites COMMAND ${Python3_EXECUTABLE} -B -m unittest discover
        -s tests/unit -p l4_sites_test.py -v)
    set_tests_properties(l4.decision_sites PROPERTIES TIMEOUT 20 WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
    add_test(NAME l5.security_pairs COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l5_security_pairs.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l5.security_pairs PROPERTIES TIMEOUT 60)
    add_test(NAME l2.same_work COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l2_same_work.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l2.same_work PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l1.capacity_smoke COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l1_capacity.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l1.capacity_smoke PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l1.scoped_capacity COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l1_capacity.py" $<TARGET_FILE:mcpguard>
        --rates 10 --mix fast catalog slow cancel stream --producer-ms 12 --consumer-ms 18
        --full --subscriptions --fault-delay-ms 25 --telemetry boundary --policies branch --require-complete)
    set_tests_properties(l1.scoped_capacity PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l1.pair_controls COMMAND ${Python3_EXECUTABLE} -m unittest discover
        -s tests/unit -p l1_pairs_test.py -v)
    set_tests_properties(l1.pair_controls PROPERTIES TIMEOUT 20
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME l1.timing_controls COMMAND ${Python3_EXECUTABLE} -B -m unittest discover
        -s tests/unit -p l1_timing_test.py -v)
    set_tests_properties(l1.timing_controls PROPERTIES TIMEOUT 20 WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
    add_test(NAME l1.cancel_output COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l1_cancel_output.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l1.cancel_output PROPERTIES TIMEOUT 30)
    add_test(NAME l1.checkpoint_delivery COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l1_checkpoint_delivery.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l1.checkpoint_delivery PROPERTIES TIMEOUT 45)
    add_test(NAME l7.catalog_model COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tools/l7_catalog_model.py")
    set_tests_properties(l7.catalog_model PROPERTIES TIMEOUT 20)
    add_library(l7_permit_gate SHARED tests/integration/l7_permit_gate.c)
    target_link_libraries(l7_permit_gate PRIVATE PkgConfig::SQLITE ${CMAKE_DL_LIBS})
    add_test(NAME l7.credential_handoff COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l7_credential_handoff.py"
        $<TARGET_FILE:mcpguard> $<TARGET_FILE:l7_permit_gate>)
    set_tests_properties(l7.credential_handoff PROPERTIES TIMEOUT 60)
    add_test(NAME l7.terminal_writeback COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l7_terminal_writeback.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l7.terminal_writeback PROPERTIES TIMEOUT 75 ENVIRONMENT "MCPGUARD_TEST_STARTUP_SECONDS=25")
    add_test(NAME l7.business_error COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l7_business_error.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l7.business_error PROPERTIES TIMEOUT 60)
    add_executable(l7_export_init tests/integration/l7_export_init.c src/routing/admin_experiments.c)
    target_compile_definitions(l7_export_init PRIVATE MCPGUARD_EXPERIMENT_SCRIPT="${CMAKE_CURRENT_SOURCE_DIR}/tools/admin_experiment.py")
    target_link_libraries(l7_export_init PRIVATE mcpguard_core)
    target_link_options(l7_export_init PRIVATE -Wl,--wrap=curl_easy_init -Wl,--wrap=pthread_create)
    add_test(NAME l7.export_init COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l7_export_init.py" $<TARGET_FILE:l7_export_init>)
    set_tests_properties(l7.export_init PROPERTIES TIMEOUT 40)
    add_test(NAME l8.claims_preflight COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l8_claims_preflight.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(l8.claims_preflight PROPERTIES TIMEOUT 60)
    add_library(l6_commit_gate SHARED tests/integration/l6_commit_gate.c)
    target_link_libraries(l6_commit_gate PRIVATE ${CMAKE_DL_LIBS} PkgConfig::SQLITE)
    add_test(NAME l6.commit_publication COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/l6_commit_publication.py" $<TARGET_FILE:mcpguard>
        $<TARGET_FILE:l6_commit_gate> --require-monotone)
    set_tests_properties(l6.commit_publication PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_executable(sse_test tests/unit/sse_test.c src/net/sse.c)
    target_include_directories(sse_test PRIVATE include)
    target_link_libraries(sse_test PRIVATE PkgConfig::EVENT)
    add_test(NAME m2.sse COMMAND sse_test)
    add_test(NAME m1.integration COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/m1.py" $<TARGET_FILE:mcpguard>)
    add_test(NAME m2.integration COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/m2.py" $<TARGET_FILE:mcpguard>)
    add_test(NAME m3.integration COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/m3.py" $<TARGET_FILE:mcpguard>)
    add_test(NAME m4.integration COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/m4.py" $<TARGET_FILE:mcpguard>)
    add_test(NAME m5.integration COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/m5.py" $<TARGET_FILE:mcpguard>)
    add_test(NAME m6.recovery COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/m6_recovery.py" $<TARGET_FILE:mcpguard>)
    add_test(NAME m6.experiments COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/m6_experiments.py" $<TARGET_FILE:mcpguard> --smoke)
    add_test(NAME u1.capacity COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u1_capacity.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u1.capacity PROPERTIES TIMEOUT 80 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u2.interop COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u2_interop.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u2.interop PROPERTIES TIMEOUT 80 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.startup_config COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_config.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.startup_config PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.registry COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_registry.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.registry PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.multitool COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_multitool.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.multitool PROPERTIES TIMEOUT 55 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.snapshot COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_snapshot.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.snapshot PROPERTIES TIMEOUT 55 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_library(approval_test_gate SHARED tests/integration/approval_gate.c)
    target_link_libraries(approval_test_gate PRIVATE PkgConfig::SQLITE ${CMAKE_DL_LIBS})
    add_test(NAME s5.approval_epoch COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s5_approval_epoch.py"
        $<TARGET_FILE:mcpguard> $<TARGET_FILE:approval_test_gate>)
    set_tests_properties(s5.approval_epoch PROPERTIES TIMEOUT 75 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.approval_worker COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_approval_worker.py"
        $<TARGET_FILE:mcpguard> $<TARGET_FILE:approval_test_gate>)
    set_tests_properties(u3.approval_worker PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.policy_snapshot COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_policy_snapshot.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.policy_snapshot PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.registry_live COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_registry_live.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.registry_live PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.fault_snapshot COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_fault_snapshot.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.fault_snapshot PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.revocation COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_revocation.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.revocation PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u3.admin COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u3_admin.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u3.admin PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u4.pin_history COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u4_pin_history.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u4.pin_history PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u4.secure_stream COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u4_secure_stream.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u4.secure_stream PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u4.sink_scope COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u4_sink_scope.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u4.sink_scope PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u4.sink_executor COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u4_sink_executor.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u4.sink_executor PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u5.fault_points COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u5_fault_points.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u5.fault_points PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u5.workflow_fault COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u5_workflow_fault.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u5.workflow_fault PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u5.circuit COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u5_circuit.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u5.circuit PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u5.deadline COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u5_deadline.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u5.deadline PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u5.catalog_retry COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u5_catalog_retry.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u5.catalog_retry PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u6.process_trace COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u6_process_trace.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u6.process_trace PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u6.metrics COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u6_metrics.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u6.metrics PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u6.trace_graph COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u6_trace_graph.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u6.trace_graph PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u6.diagnosis COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u6_diagnosis.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u6.diagnosis PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u7.diagnosis_workflow COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u7_diagnosis_workflow.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u7.diagnosis_workflow PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u7.model_adapter COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u7_model_adapter.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u7.model_adapter PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u8.roles_audit COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u8_roles_audit.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u8.roles_audit PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u8.fault_stop COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u8_fault_stop.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u8.fault_stop PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u8.web COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u8_web.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u8.web PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u8.approval COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u8_approval.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u8.approval PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME live.calls COMMAND ${Python3_EXECUTABLE} -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/live_calls.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(live.calls PROPERTIES TIMEOUT 65 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u8.experiments COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u8_experiments.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u8.experiments PROPERTIES TIMEOUT 85 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u9.telemetry_backoff COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u9_telemetry_backoff.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u9.telemetry_backoff PROPERTIES TIMEOUT 50 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME h2.otlp_ack COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/h2_otlp_ack.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(h2.otlp_ack PROPERTIES TIMEOUT 50 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME p1.otlp_spool COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/p1_otlp_spool.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(p1.otlp_spool PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s1.spool_groups COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s1_spool_groups.py" $<TARGET_FILE:mcpguard> --large-groups)
    set_tests_properties(s1.spool_groups PROPERTIES TIMEOUT 70 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s1.spool_ingest COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s1_spool_ingest.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s1.spool_ingest PROPERTIES TIMEOUT 70 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s1.spool_wire COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s1_spool_ingest.py" $<TARGET_FILE:mcpguard> --wire)
    set_tests_properties(s1.spool_wire PROPERTIES TIMEOUT 70 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s2.principals COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s2_principals.py" $<TARGET_FILE:mcpguard> --quota)
    set_tests_properties(s2.principals PROPERTIES TIMEOUT 70 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME s2.authorization_publish COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/s2_authorization_publish.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(s2.authorization_publish PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME p3.mrtr_registry COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/p3_mrtr_registry.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(p3.mrtr_registry PROPERTIES TIMEOUT 65 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME p4.schema COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/p4_schema.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(p4.schema PROPERTIES TIMEOUT 65 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME p4.catalog_budget COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/p4_catalog_budget.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(p4.catalog_budget PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME p5.upstream_bearer COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/p5_upstream_bearer.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(p5.upstream_bearer PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME p5.trusted_dns COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/p5_trusted_dns.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(p5.trusted_dns PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME p7.subscriptions COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/p7_subscriptions.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(p7.subscriptions PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME h4.pagination COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/h4_pagination.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(h4.pagination PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME h4.mrtr COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/h4_mrtr.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(h4.mrtr PROPERTIES TIMEOUT 65 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME h4.param_headers COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/h4_param_headers.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(h4.param_headers PROPERTIES TIMEOUT 35 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME h5.https COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/h5_https.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(h5.https PROPERTIES TIMEOUT 60 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME h6.history COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/h6_history.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(h6.history PROPERTIES TIMEOUT 70 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u5.fault_transport COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u5_fault_transport.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u5.fault_transport PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u5.workflow_replay COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u5_workflow_replay.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u5.workflow_replay PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    add_test(NAME u7.catalog_fixture COMMAND ${Python3_EXECUTABLE}
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/integration/u7_catalog_fixture.py" $<TARGET_FILE:mcpguard>)
    set_tests_properties(u7.catalog_fixture PROPERTIES TIMEOUT 45 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    set_tests_properties(m6.experiments PROPERTIES TIMEOUT 90 ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
    set_tests_properties(m1.integration m2.integration m3.integration m4.integration m5.integration m6.recovery PROPERTIES TIMEOUT 25)
    set_tests_properties(m1.integration m2.integration m3.integration m4.integration m5.integration m6.recovery PROPERTIES ENVIRONMENT "PYTHONDONTWRITEBYTECODE=1")
endif()
