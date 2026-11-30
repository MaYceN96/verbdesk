package panel

import com.sun.net.httpserver.HttpServer
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import panel.audit.PanelAuditWriter
import panel.config.PanelConfig
import panel.config.PanelConfigManager
import panel.config.PythonProbeOutput
import panel.gateway.ActionOutcome
import panel.gateway.GatewayClient
import panel.gateway.LoginOutcome
import panel.gateway.StateOutcome
import panel.i18n.AppLanguage
import panel.i18n.I18nRegistry
import panel.proxy.ProxyNode
import panel.proxy.SingBoxManager
import panel.services.ManagedServiceId
import panel.services.PidRecord
import panel.services.ProbeHealth
import panel.services.ServiceManager
import panel.services.ServiceRuntimeAdapter
import panel.skin.SkinLoadResult
import panel.skin.SkinManager
import panel.skin.SkinValidator
import panel.sysops.ElevatedSubprocessRunner
import panel.sysops.SysOpResult
import panel.sysops.SystemActionExecutor
import java.net.InetSocketAddress
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.time.Instant
import java.util.Base64
import kotlin.io.path.createTempDirectory
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertIs
import kotlin.test.assertNull
import kotlin.test.assertTrue

class PanelAcceptanceTests {

    @Test
    fun authBridgeClientContractAndHostEnforcement() {
        // M10: 非法 Host 直接拒绝
        assertFailsWith<IllegalArgumentException> {
            GatewayClient("evil.example:56202")
        }

        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        var loginBodies = mutableListOf<String>()
        var expired = false
        var dropIsManager = false

        server.createContext("/console/login") { ex ->
            val body = ex.requestBody.readAllBytes().toString(StandardCharsets.UTF_8)
            loginBodies.add(body)
            val pw = Json.parseToJsonElement(body).jsonObject["password"]?.jsonPrimitive?.content
            val (code, resp) = when (pw) {
                "good-pw-8" -> 200 to """{"ok":true,"session":"tok_mem_123","expires_at":"2026-11-28T06:00:00Z"}"""
                "locked" -> 401 to """{"ok":false,"error":"denied","retry_after_s":300}"""
                else -> 401 to """{"ok":false,"error":"denied"}"""
            }
            val bytes = resp.toByteArray(StandardCharsets.UTF_8)
            ex.sendResponseHeaders(code, bytes.size.toLong())
            ex.responseBody.use { it.write(bytes) }
        }
        server.createContext("/console/state") { ex ->
            val hdr = ex.requestHeaders.getFirst("X-Console-Session")
            if (expired || hdr != "tok_mem_123") {
                val bytes = """{"ok":false,"error":"denied"}""".toByteArray(StandardCharsets.UTF_8)
                ex.sendResponseHeaders(401, bytes.size.toLong())
                ex.responseBody.use { it.write(bytes) }
                return@createContext
            }
            val mgrField = if (dropIsManager) "" else ""","is_manager":true"""
            val payload = """
                {
                  "ok":true,
                  "managers":["owner_mgr"],
                  "keys":[{"id":"k_1","caller":"owner_mgr","scopes":["gui","shell"],"full_access":false,"derived_status":"active","created":"2026-11-28T00:00:00","note":""$mgrField}],
                  "broker":{"ok":true,"status":"ok","dialog_busy":false},
                  "gateway_audit":[],
                  "broker_audit":[]
                }
            """.trimIndent().toByteArray(StandardCharsets.UTF_8)
            ex.sendResponseHeaders(200, payload.size.toLong())
            ex.responseBody.use { it.write(payload) }
        }
        server.createContext("/console/action") { ex ->
            val hdr = ex.requestHeaders.getFirst("X-Console-Session")
            val cookie = ex.requestHeaders.getFirst("Cookie")
            if (hdr != "tok_mem_123" || cookie != null) {
                val bytes = """{"ok":false,"error":"denied"}""".toByteArray(StandardCharsets.UTF_8)
                ex.sendResponseHeaders(401, bytes.size.toLong())
                ex.responseBody.use { it.write(bytes) }
                return@createContext
            }
            val bytes = """{"ok":true,"verified":true,"result":{"status":"success","key_id":"k_new1","plaintext":"dv_pt_abc"}}""".toByteArray(StandardCharsets.UTF_8)
            ex.sendResponseHeaders(200, bytes.size.toLong())
            ex.responseBody.use { it.write(bytes) }
        }
        server.createContext("/console/logout") { ex ->
            ex.sendResponseHeaders(200, -1)
            ex.close()
        }
        server.start()

        try {
            val client = GatewayClient("127.0.0.1:56202", baseUrlOverride = "http://127.0.0.1:${server.address.port}")
            assertFalse(client.isUnlocked())

            // M5/M11: 输错与锁定
            val bad = client.login("wrong")
            assertIs<LoginOutcome.Denied>(bad)
            assertNull(bad.retryAfterS)
            val locked = client.login("locked")
            assertIs<LoginOutcome.Denied>(locked)
            assertEquals(300, locked.retryAfterS)

            // 登录只发 password 一个字段
            val ok = client.login("good-pw-8")
            assertIs<LoginOutcome.Success>(ok)
            assertTrue(client.isUnlocked())
            assertEquals(setOf("password"), Json.parseToJsonElement(loginBodies.last()).jsonObject.keys)

            // M22: is_manager 存在与缺失降级
            val st1 = client.fetchState()
            assertIs<StateOutcome.Success>(st1)
            assertEquals(true, st1.state.keys.first().isManager)
            dropIsManager = true
            val st2 = client.fetchState()
            assertIs<StateOutcome.Success>(st2)
            assertNull(st2.state.keys.first().isManager)

            // M26: 未定义字段在客户端即被拒
            val badAct = client.invokeAction("keys_create", mapOf("target_caller" to JsonPrimitive("a"), "confirm" to JsonPrimitive(true)))
            assertIs<ActionOutcome.Rejected>(badAct)
            assertEquals("invalid_args", badAct.code)

            // M9: 合法发起走 X-Console-Session 头，create/rotate 成功回传明文
            val goodAct = client.invokeAction("keys_create", mapOf("target_caller" to JsonPrimitive("a")))
            assertIs<ActionOutcome.Receipt>(goodAct)
            assertTrue(goodAct.ok)
            assertEquals("dv_pt_abc", goodAct.plaintext)

            // M6: 过期回锁
            expired = true
            val stExp = client.fetchState()
            assertIs<StateOutcome.Unauthorized>(stExp)
            assertFalse(client.isUnlocked())
        } finally {
            server.stop(0)
        }
    }

    @Test
    fun proxyThreeInputsConvergeAndBinaryHashChecked() {
        val dir = createTempDirectory("panel-proxy-")
        val existingCfg = dir.resolve("existing.json")
        Files.writeString(
            existingCfg,
            """{"outbounds":[{"tag":"hk-1","type":"trojan","server":"example.com","server_port":443,"password":"secret"}]}""",
            StandardCharsets.UTF_8,
        )
        val bin = dir.resolve("sing-box.exe")
        Files.writeString(bin, "dummy-sing-box-binary", StandardCharsets.UTF_8)
        val expectedHash = SingBoxManager.sha256File(bin)

        val mgr = SingBoxManager(
            generatedConfigPath = dir.resolve("gen.json"),
            singBoxBinaryPath = bin,
            expectedBinarySha256 = expectedHash,
        )
        assertTrue(mgr.verifyBinaryHash().isSuccess)
        // M37: 篡改二进制报警拒启
        Files.writeString(bin, "tampered", StandardCharsets.UTF_8)
        assertTrue(mgr.verifyBinaryHash().isFailure)

        // M35/M36: 三路输入汇合等价
        val c1 = mgr.importFromExistingConfig(existingCfg).getOrThrow()
        val c2 = mgr.parseShareLinks("trojan://secret@example.com:443#hk-1").getOrThrow()
        val c3 = mgr.fromManualNode(ProxyNode(tag = "hk-1", protocol = "trojan", server = "example.com", port = 443, credential = "secret")).getOrThrow()
        assertEquals(c1, c2)
        assertEquals(c2, c3)
        mgr.writeNormalizedConfig(c1).getOrThrow()
        assertEquals(listOf("hk-1"), mgr.availableNodeTags())

        // 合并节点、生成标准 sing-box 运行配置与删除节点
        val c4 = mgr.parseShareLinks("vless://11111111-1111-1111-1111-111111111111@vless.example.com:443#us-2").getOrThrow()
        mgr.mergeNodes(c4).getOrThrow()
        assertEquals(listOf("hk-1", "us-2"), mgr.availableNodeTags())
        val runtimePath = mgr.writeRuntimeConfig().getOrThrow()
        val runtimeText = Files.readString(runtimePath, StandardCharsets.UTF_8)
        assertTrue(runtimeText.contains("\"inbounds\"") && runtimeText.contains("\"outbounds\"") && runtimeText.contains("hk-1"))

        mgr.removeNode("hk-1").getOrThrow()
        assertEquals(listOf("us-2"), mgr.availableNodeTags())
        mgr.removeNode("us-2").getOrThrow()
        assertEquals(emptyList(), mgr.availableNodeTags())
        assertFalse(Files.exists(mgr.generatedConfigPath))
    }

    @Test
    fun servicesOrderPidReclaimAndSeparateProbes() {
        val dir = createTempDirectory("panel-svc-")
        val events = mutableListOf<String>()
        var gatewayHealth = false
        var reverseSsh = false
        var nextPid = 1000L

        val runtime = object : ServiceRuntimeAdapter {
            val alivePids = mutableMapOf<Long, String>()
            override fun isPortListening(port: Int): Boolean = port in setOf(56201, 56202)
            override fun isProcessAliveWithCmd(pid: Long, expectedCommandSubstring: String): Boolean =
                alivePids[pid]?.contains(expectedCommandSubstring) == true
            override fun querySshdServiceState(): String = "Running"
            override fun queryMuxSessionCount(pid: Long): Int? = 2
            override fun queryRelayRecentTraffic(): Boolean = false
            override fun queryGatewayHealth(): Boolean = gatewayHealth
            override fun queryReverseSshAlive(): Boolean = reverseSsh
            override fun startSshdService(): Result<Unit> = Result.success(Unit).also { events.add("start:sshd") }
            override fun stopSshdService(): Result<Unit> = Result.success(Unit).also { events.add("stop:sshd") }
            override fun startManagedProcess(id: ManagedServiceId, commandLine: List<String>, workDir: Path?): Result<Long> {
                events.add("start:${id.id}")
                val pid = nextPid++
                alivePids[pid] = commandLine.joinToString(" ")
                return Result.success(pid)
            }
            override fun stopProcessTree(pid: Long): Result<Unit> {
                val cmd = alivePids.remove(pid) ?: ""
                events.add("stop:${cmd.substringBefore(" ")}")
                return Result.success(Unit)
            }
        }

        val singBox = SingBoxManager(generatedConfigPath = dir.resolve("gen.json"), singBoxBinaryPath = dir.resolve("sb.exe"))
        Files.writeString(singBox.singBoxBinaryPath, "sb", StandardCharsets.UTF_8)
        singBox.writeNormalizedConfig(singBox.fromManualNode(ProxyNode("n1", "trojan", "1.2.3.4", 443, "pw")).getOrThrow()).getOrThrow()

        val svc = ServiceManager(
            pidDir = dir.resolve("pids"),
            runtime = runtime,
            singBoxManager = singBox,
            commandConfigs = mapOf(
                ManagedServiceId.MUX to listOf("mux", "--serve"),
                ManagedServiceId.RELAY to listOf("relay", "--port", "56201"),
                ManagedServiceId.GATEWAY to listOf("gateway", "--port", "56202"),
                ManagedServiceId.TUNNEL to listOf("tunnel", "--run"),
            ),
        )

        // M25: 启动顺序 sshd -> mux -> relay -> gateway -> tunnel
        svc.startAllOrdered()
        assertEquals(listOf("start:sshd", "start:mux", "start:relay", "start:gateway", "start:tunnel"), events)

        // M27: 网关未就绪时 relay 为暂态黄，tunnel 出口活回程断报红
        val probes1 = svc.probeAll().associateBy { it.id }
        assertEquals(ProbeHealth.YELLOW_TRANSIENT, probes1[ManagedServiceId.RELAY]?.overall)
        assertEquals("egress_up_reverse_down", probes1[ManagedServiceId.TUNNEL]?.detail)

        // 网关就绪但无流量 -> relay 为灰（不误报红）
        gatewayHealth = true
        reverseSsh = true
        val probes2 = svc.probeAll().associateBy { it.id }
        assertEquals(ProbeHealth.GRAY_IDLE, probes2[ManagedServiceId.RELAY]?.overall)
        assertEquals(ProbeHealth.GREEN, probes2[ManagedServiceId.TUNNEL]?.overall)

        // M26: PID 同但命令行不同，不认回
        svc.writePidRecord(PidRecord("mux", 1000L, "other-unrelated-exe", Instant.now().toString()))
        assertFalse(svc.reclaimPidRecord(ManagedServiceId.MUX).second)

        // M25/M28: 反序停止与卸载清理
        events.clear()
        svc.uninstallCleanup().getOrThrow()
        assertTrue(events.first() == "stop:tunnel" && events.last() == "stop:sshd")
        assertFalse(Files.exists(singBox.generatedConfigPath))
    }

    @Test
    fun systemActionsWhitelistSshAndAuditFailClosed() {
        val dir = createTempDirectory("panel-sys-")
        val auditPath = dir.resolve("panel-audit.jsonl")
        val audit = PanelAuditWriter(auditPath)
        val sshFile = dir.resolve("administrators_authorized_keys")
        val singBox = SingBoxManager(generatedConfigPath = dir.resolve("gen.json"))
        val cfg = singBox.fromManualNode(ProxyNode("n1", "trojan", "1.2.3.4", 443, "pw")).getOrThrow()
        singBox.writeNormalizedConfig(cfg).getOrThrow()

        var uacCalled = 0
        val fakeUac = object : ElevatedSubprocessRunner {
            override fun runConsolePasswordSetup(
                dvKeysPath: Path,
                apiKeysPath: Path?,
                pythonExe: String,
                workDir: Path?,
            ): Result<Unit> = Result.success(Unit)
            override fun runSshKeyWriteElevated(targetFile: Path, updatedLines: List<String>, confirmSummary: String): Result<Unit> {
                uacCalled++
                Files.write(targetFile, updatedLines, StandardCharsets.UTF_8)
                return Result.success(Unit)
            }
        }
        val svc = ServiceManager(pidDir = dir.resolve("pids"), singBoxManager = singBox)
        val exec = SystemActionExecutor(
            auditWriter = audit,
            serviceManager = svc,
            singBoxManager = singBox,
            sshAuthorizedKeysPath = sshFile,
            uacRunner = fakeUac,
        )

        // M29/M31/M32: 白名单外拒绝
        assertIs<SysOpResult.Rejected>(exec.executeServiceAction("service_start", "wuauserv"))
        assertIs<SysOpResult.Rejected>(exec.executeProcessAction("process_start", "powershell"))
        assertIs<SysOpResult.Rejected>(exec.rejectUnknownSystemAction("run_shell"))

        // M18/M30: 添加 SSH 公钥与防重复、审计只记指纹不记原文
        val blob = Base64.getEncoder().encodeToString(ByteArray(32) { 7 })
        val keyLine = "ssh-ed25519 $blob owner_test"
        val addRes = exec.addSshKey(keyLine)
        assertIs<SysOpResult.Success>(addRes)
        assertEquals(1, uacCalled)
        assertIs<SysOpResult.Rejected>(exec.addSshKey(keyLine)) // 重复拦下

        val auditText = Files.readString(auditPath, StandardCharsets.UTF_8)
        assertFalse(auditText.contains(blob))
        assertTrue(auditText.contains("SHA256:"))

        // M34: 审计不可写时 fail-closed
        val badAudit = PanelAuditWriter(dir.resolve("missing_dir_as_file"))
        Files.writeString(dir.resolve("missing_dir_as_file"), "not a dir", StandardCharsets.UTF_8)
        // 用不可写父路径测试
        val unwritableAudit = PanelAuditWriter(dir.resolve("missing_dir_as_file").resolve("panel-audit.jsonl"))
        val execBlocked = SystemActionExecutor(unwritableAudit, svc, singBox, sshFile, fakeUac)
        val blocked = execBlocked.switchProxyNode("n1")
        assertIs<SysOpResult.Rejected>(blocked)
        assertEquals("not-executed", blocked.status)
    }

    @Test
    fun skinsValidationAndI18nCompleteness() {
        val dir = createTempDirectory("panel-skin-")
        val sm = SkinManager(dir)
        assertEquals("study", sm.defaultSkin.id)

        // M38/M41: 非法槽位、低对比度、亮灰同亮、自带字体 -> 全部拒收并回退
        Files.writeString(
            dir.resolve("bad-extra.json"),
            """{"background":"#0F141C","surface":"#171E29","text":"#F3EDE2","accent":"#E09F3E","active":"#5EEAD4","inactive":"#64748B","fontName":"Segoe UI","cornerRadiusDp":12,"decorations":[],"extraSlot":1}""",
            StandardCharsets.UTF_8,
        )
        assertIs<SkinLoadResult.Rejected>(sm.loadSkin("bad-extra"))

        Files.writeString(
            dir.resolve("bad-contrast.json"),
            """{"background":"#101010","surface":"#171E29","text":"#151515","accent":"#E09F3E","active":"#5EEAD4","inactive":"#64748B","fontName":"Segoe UI","cornerRadiusDp":12,"decorations":[]}""",
            StandardCharsets.UTF_8,
        )
        assertIs<SkinLoadResult.Rejected>(sm.loadSkin("bad-contrast"))

        Files.writeString(
            dir.resolve("bad-luma.json"),
            """{"background":"#0F141C","surface":"#171E29","text":"#F3EDE2","accent":"#E09F3E","active":"#808080","inactive":"#828282","fontName":"Segoe UI","cornerRadiusDp":12,"decorations":[]}""",
            StandardCharsets.UTF_8,
        )
        assertIs<SkinLoadResult.Rejected>(sm.loadSkin("bad-luma"))

        val fontReject = SkinValidator.parseAndValidate(
            "bad-font",
            Files.readString(dir.resolve("bad-extra.json")),
            directoryFiles = listOf("custom.ttf"),
        )
        assertTrue(fontReject.isFailure)

        // M43/M44: 三语键集完全一致且非空
        val i18n = I18nRegistry.loadFromResources()
        val zhKeys = i18n.keysFor(AppLanguage.ZH)
        val enKeys = i18n.keysFor(AppLanguage.EN)
        val jaKeys = i18n.keysFor(AppLanguage.JA)
        assertTrue(zhKeys.isNotEmpty())
        assertEquals(zhKeys, enKeys)
        assertEquals(zhKeys, jaKeys)
    }

    @Test
    fun panelConfigValidationAndServiceLaunchResolution() {
        val dir = createTempDirectory("panel-cfg-")
        val cfgPath = dir.resolve("panel-config.json")
        val projectRoot = dir.resolve("verbdesk-repo")
        Files.createDirectories(projectRoot)

        val mgr = PanelConfigManager(
            configPath = cfgPath,
            pythonProbeFn = { cmd ->
                when {
                    cmd == listOf("py", "-3") -> PythonProbeOutput("C:\\Python310\\python.exe", "3.10.6")
                    cmd == listOf("python") -> PythonProbeOutput("C:\\Python311\\python.exe", "3.11.15")
                    cmd.firstOrNull()?.contains("311") == true -> PythonProbeOutput(cmd.first(), "3.11.15")
                    cmd.firstOrNull()?.contains("310") == true -> PythonProbeOutput(cmd.first(), "3.10.6")
                    else -> null
                }
            },
        )

        // 默认空配置
        assertEquals("", mgr.current().projectDir)
        assertFalse(mgr.current().wizardCompleted)

        // 缺文件时明确列出
        val missingRes = mgr.validateProjectDir(projectRoot.toString())
        assertFalse(missingRes.ok)
        assertEquals(listOf("bin/dv-keys.py", "dv/entry/http.py", "dv/entry/relay.py"), missingRes.missingFiles)

        // 补齐必需文件后校验通过
        Files.createDirectories(projectRoot.resolve("bin"))
        Files.createDirectories(projectRoot.resolve("dv").resolve("entry"))
        Files.writeString(projectRoot.resolve("bin/dv-keys.py"), "# dv-keys", StandardCharsets.UTF_8)
        Files.writeString(projectRoot.resolve("dv/entry/http.py"), "# http", StandardCharsets.UTF_8)
        Files.writeString(projectRoot.resolve("dv/entry/relay.py"), "# relay", StandardCharsets.UTF_8)
        Files.writeString(projectRoot.resolve("config.example.json"), """{"providers":{}}""", StandardCharsets.UTF_8)
        assertTrue(mgr.validateProjectDir(projectRoot.toString()).ok)

        // Python 3.10 拒绝，自动探测命中 3.11.15
        val lowPy = mgr.validatePython("C:\\Python310\\python.exe")
        assertFalse(lowPy.ok)
        assertEquals("python_version_too_low", lowPy.errorReason)

        val detected = mgr.detectPython()
        assertTrue(detected.ok)
        assertEquals("C:\\Python311\\python.exe", detected.resolvedPath)

        // 持久化并验证服务启动命令与 workDir
        mgr.save(
            PanelConfig(
                projectDir = projectRoot.toString(),
                pythonPath = detected.resolvedPath,
                language = "en",
                wizardCompleted = true,
            ),
        ).getOrThrow()

        val reloaded = PanelConfigManager(configPath = cfgPath)
        assertEquals(projectRoot.toString(), reloaded.current().projectDir)
        assertTrue(reloaded.current().wizardCompleted)

        val singBox = SingBoxManager(dir.resolve("sb.json"), dir.resolve("sing-box.exe"))
        val gw = mgr.resolveServiceLaunch(ManagedServiceId.GATEWAY, singBox).getOrThrow()
        assertEquals(listOf("C:\\Python311\\python.exe", "-m", "dv.entry.http", "--port", "56202"), gw.command)
        assertEquals(projectRoot.toAbsolutePath(), gw.workDir)
        assertTrue(Files.isRegularFile(projectRoot.resolve("config.json")))

        val relay = mgr.resolveServiceLaunch(ManagedServiceId.RELAY, singBox).getOrThrow()
        assertEquals(listOf("C:\\Python311\\python.exe", "-m", "dv.entry.relay", "--listen"), relay.command)
        assertEquals(projectRoot.toAbsolutePath(), relay.workDir)

        val dvKeys = mgr.resolveDvKeysPath().getOrThrow()
        assertEquals(projectRoot.resolve("bin").resolve("dv-keys.py").toAbsolutePath(), dvKeys)

        // mux 缺少文件时明确报错而非静默失败
        val muxErr = mgr.resolveServiceLaunch(ManagedServiceId.MUX, singBox)
        assertTrue(muxErr.isFailure)
        assertTrue(muxErr.exceptionOrNull()?.message?.contains("mux") == true)
    }
}
