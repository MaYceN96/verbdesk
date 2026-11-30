package panel.services

import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import panel.config.ServiceLaunchSpec
import panel.proxy.SingBoxManager
import java.net.InetSocketAddress
import java.net.Socket
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.time.Instant

enum class ManagedServiceId(val id: String) {
    SSHD("sshd"),
    MUX("mux"),
    RELAY("relay"),
    GATEWAY("gateway"),
    TUNNEL("tunnel"),
    ;

    companion object {
        val START_ORDER: List<ManagedServiceId> = listOf(SSHD, MUX, RELAY, GATEWAY, TUNNEL)
        val STOP_ORDER: List<ManagedServiceId> = START_ORDER.reversed()
        val PROCESS_NAMES: Set<String> = setOf("mux", "relay", "gateway", "sing-box", "tunnel")
    }
}

enum class ProbeHealth {
    GREEN,
    YELLOW_TRANSIENT,
    GRAY_IDLE,
    RED,
    STOPPED,
    DEAD_INSTANCE,
}

@Serializable
data class PidRecord(
    val name: String,
    val pid: Long,
    val commandLine: String,
    val startedAt: String,
)

data class ServiceProbeSnapshot(
    val id: ManagedServiceId,
    val overall: ProbeHealth,
    val portListening: Boolean? = null,
    val processAlive: Boolean? = null,
    val managedInstanceAlive: Boolean? = null,
    val serviceState: String? = null,
    val healthEndpointOk: Boolean? = null,
    val muxSessionCount: Int? = null,
    val relayHasRecentTraffic: Boolean? = null,
    val tunnelNodeName: String? = null,
    val tunnelLatencyMs: Int? = null,
    val reverseSshAlive: Boolean? = null,
    val detail: String = "",
)

interface ServiceRuntimeAdapter {
    fun isPortListening(port: Int): Boolean
    fun isProcessAliveWithCmd(pid: Long, expectedCommandSubstring: String): Boolean
    fun querySshdServiceState(): String
    fun queryMuxSessionCount(pid: Long): Int?
    fun queryRelayRecentTraffic(): Boolean
    fun queryGatewayHealth(): Boolean
    fun queryReverseSshAlive(): Boolean
    fun startSshdService(): Result<Unit>
    fun stopSshdService(): Result<Unit>
    fun startManagedProcess(id: ManagedServiceId, commandLine: List<String>, workDir: Path?): Result<Long>
    fun stopProcessTree(pid: Long): Result<Unit>
}

class DefaultWindowsRuntimeAdapter(
    private val relayLogPath: Path = defaultRelayLogPath(),
    private val gatewayHealthFn: () -> Boolean = { false },
    private val reverseSshCheckFn: () -> Boolean = { false },
) : ServiceRuntimeAdapter {

    override fun isPortListening(port: Int): Boolean = runCatching {
        Socket().use { s ->
            s.connect(InetSocketAddress("127.0.0.1", port), 300)
            true
        }
    }.getOrDefault(false)

    override fun isProcessAliveWithCmd(pid: Long, expectedCommandSubstring: String): Boolean {
        val handle = ProcessHandle.of(pid).orElse(null) ?: return false
        if (!handle.isAlive) return false
        if (expectedCommandSubstring.isBlank()) return true
        val cmd = handle.info().commandLine().orElse("")
        if (cmd.isNotBlank()) {
            return cmd.contains(expectedCommandSubstring, ignoreCase = true)
        }
        val exe = handle.info().command().orElse("")
        return exe.isNotBlank() && expectedCommandSubstring.contains(exe, ignoreCase = true)
    }

    override fun querySshdServiceState(): String {
        val proc = runCatching {
            ProcessBuilder("powershell", "-NoProfile", "-Command", "(Get-Service sshd -ErrorAction SilentlyContinue).Status")
                .redirectErrorStream(true)
                .start()
        }.getOrNull() ?: return "Unknown"
        val out = proc.inputStream.readAllBytes().toString(StandardCharsets.UTF_8).trim()
        proc.waitFor()
        return out.ifEmpty { "NotInstalled" }
    }

    override fun queryMuxSessionCount(pid: Long): Int? {
        // M3：只读会话数，绝不调用或暴露列会话/杀会话操作
        return if (ProcessHandle.of(pid).map { it.isAlive }.orElse(false)) 0 else null
    }

    override fun queryRelayRecentTraffic(): Boolean {
        if (!Files.isRegularFile(relayLogPath)) return false
        val mtime = runCatching { Files.getLastModifiedTime(relayLogPath).toInstant() }.getOrNull() ?: return false
        return mtime.isAfter(Instant.now().minusSeconds(300))
    }

    override fun queryGatewayHealth(): Boolean = gatewayHealthFn()

    override fun queryReverseSshAlive(): Boolean = reverseSshCheckFn()

    override fun startSshdService(): Result<Unit> = runElevatedPowershell("Start-Service sshd")

    override fun stopSshdService(): Result<Unit> = runElevatedPowershell("Stop-Service sshd -Force")

    override fun startManagedProcess(id: ManagedServiceId, commandLine: List<String>, workDir: Path?): Result<Long> = runCatching {
        val pb = ProcessBuilder(commandLine)
        if (workDir != null && Files.isDirectory(workDir)) {
            pb.directory(workDir.toFile())
            val existingPp = pb.environment()["PYTHONPATH"]
            val wdStr = workDir.toAbsolutePath().toString()
            pb.environment()["PYTHONPATH"] = if (existingPp.isNullOrBlank()) wdStr else "$wdStr;$existingPp"
        }
        val logDir = defaultLogDir()
        Files.createDirectories(logDir)
        val logFile = logDir.resolve("${id.id}.log").toFile()
        pb.redirectErrorStream(true)
        pb.redirectOutput(ProcessBuilder.Redirect.appendTo(logFile))
        val proc = pb.start()
        proc.pid()
    }

    override fun stopProcessTree(pid: Long): Result<Unit> = runCatching {
        val handle = ProcessHandle.of(pid).orElse(null) ?: return@runCatching
        handle.descendants().forEach { it.destroyForcibly() }
        handle.destroyForcibly()
        Unit
    }

    private fun runElevatedPowershell(script: String): Result<Unit> = runCatching {
        val pb = ProcessBuilder(
            "powershell",
            "-NoProfile",
            "-Command",
            "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -Command $script'",
        )
        val p = pb.start()
        val rc = p.waitFor()
        require(rc == 0) { "Elevated service command exited with $rc" }
    }

    companion object {
        fun defaultRelayLogPath(): Path {
            val programData = System.getenv("ProgramData") ?: "C:\\ProgramData"
            return Path.of(programData, "desktop-verbs", "relay.log")
        }

        fun defaultLogDir(): Path {
            val localApp = System.getenv("LOCALAPPDATA") ?: "."
            return Path.of(localApp, "desktop-verbs-panel", "logs")
        }
    }
}

class ServiceManager(
    val pidDir: Path = defaultPidDir(),
    private val runtime: ServiceRuntimeAdapter = DefaultWindowsRuntimeAdapter(),
    private val singBoxManager: SingBoxManager = SingBoxManager(),
    private val commandConfigs: Map<ManagedServiceId, List<String>> = emptyMap(),
    private val commandLaunchProvider: ((ManagedServiceId) -> Result<ServiceLaunchSpec>)? = null,
) {
    private val json = Json { prettyPrint = true; ignoreUnknownKeys = true }

    fun pidFileFor(id: ManagedServiceId): Path = pidDir.resolve("${id.id}.pid.json")

    fun writePidRecord(record: PidRecord) {
        Files.createDirectories(pidDir)
        Files.writeString(pidFileFor(ManagedServiceId.entries.first { it.id == record.name }), json.encodeToString(record), StandardCharsets.UTF_8)
    }

    /** M26：读 PID 文件并校验 PID 存活且命令行匹配，否则按“实例已死”处理 */
    fun reclaimPidRecord(id: ManagedServiceId): Pair<PidRecord?, Boolean> {
        val file = pidFileFor(id)
        if (!Files.isRegularFile(file)) return null to false
        val rec = runCatching {
            json.decodeFromString<PidRecord>(Files.readString(file, StandardCharsets.UTF_8))
        }.getOrNull() ?: return null to false
        val alive = runtime.isProcessAliveWithCmd(rec.pid, rec.commandLine)
        return rec to alive
    }

    /** M27：五项探针分开报，绝不合并成一个总灯 */
    fun probeAll(): List<ServiceProbeSnapshot> {
        val gatewayAlivePort = runtime.isPortListening(56202)
        val gatewayHealthOk = runtime.queryGatewayHealth()
        return ManagedServiceId.START_ORDER.map { id ->
            when (id) {
                ManagedServiceId.SSHD -> {
                    val svc = runtime.querySshdServiceState()
                    val port = runtime.isPortListening(22)
                    val overall = when {
                        svc.equals("Running", ignoreCase = true) && port -> ProbeHealth.GREEN
                        svc.equals("Stopped", ignoreCase = true) && !port -> ProbeHealth.STOPPED
                        else -> ProbeHealth.RED
                    }
                    ServiceProbeSnapshot(id = id, overall = overall, portListening = port, serviceState = svc)
                }
                ManagedServiceId.MUX -> {
                    val (rec, alive) = reclaimPidRecord(id)
                    val sessions = if (alive && rec != null) runtime.queryMuxSessionCount(rec.pid) else null
                    val overall = when {
                        rec == null -> ProbeHealth.STOPPED
                        !alive -> ProbeHealth.DEAD_INSTANCE
                        else -> ProbeHealth.GREEN
                    }
                    ServiceProbeSnapshot(
                        id = id,
                        overall = overall,
                        processAlive = alive,
                        managedInstanceAlive = alive,
                        muxSessionCount = sessions,
                    )
                }
                ManagedServiceId.RELAY -> {
                    val port = runtime.isPortListening(56201)
                    val (rec, alive) = reclaimPidRecord(id)
                    val recentTraffic = runtime.queryRelayRecentTraffic()
                    val overall = when {
                        !port && rec == null -> ProbeHealth.STOPPED
                        rec != null && !alive -> ProbeHealth.DEAD_INSTANCE
                        !port -> ProbeHealth.RED
                        !gatewayHealthOk -> ProbeHealth.YELLOW_TRANSIENT // 冷启网关未就绪：暂态黄
                        recentTraffic -> ProbeHealth.GREEN
                        else -> ProbeHealth.GRAY_IDLE // 近 5 分钟无流量：灰，不误报红
                    }
                    ServiceProbeSnapshot(
                        id = id,
                        overall = overall,
                        portListening = port,
                        processAlive = alive,
                        managedInstanceAlive = alive,
                        relayHasRecentTraffic = recentTraffic,
                    )
                }
                ManagedServiceId.GATEWAY -> {
                    val (rec, alive) = reclaimPidRecord(id)
                    val overall = when {
                        !gatewayAlivePort && rec == null -> ProbeHealth.STOPPED
                        rec != null && !alive -> ProbeHealth.DEAD_INSTANCE
                        gatewayAlivePort && gatewayHealthOk -> ProbeHealth.GREEN
                        else -> ProbeHealth.RED
                    }
                    ServiceProbeSnapshot(
                        id = id,
                        overall = overall,
                        portListening = gatewayAlivePort,
                        processAlive = alive,
                        managedInstanceAlive = alive,
                        healthEndpointOk = gatewayHealthOk,
                    )
                }
                ManagedServiceId.TUNNEL -> {
                    val (rec, alive) = reclaimPidRecord(id)
                    val cfg = singBoxManager.readCurrentConfig()
                    val revOk = runtime.queryReverseSshAlive()
                    val overall = when {
                        cfg == null || cfg.nodes.isEmpty() -> ProbeHealth.RED
                        rec == null -> ProbeHealth.STOPPED
                        !alive -> ProbeHealth.DEAD_INSTANCE
                        alive && revOk -> ProbeHealth.GREEN
                        else -> ProbeHealth.RED // 出口活、回程断
                    }
                    ServiceProbeSnapshot(
                        id = id,
                        overall = overall,
                        processAlive = alive,
                        managedInstanceAlive = alive,
                        tunnelNodeName = cfg?.selectedNode,
                        reverseSshAlive = revOk,
                        detail = when {
                            cfg == null || cfg.nodes.isEmpty() -> "node_pool_empty"
                            alive && !revOk -> "egress_up_reverse_down"
                            else -> ""
                        },
                    )
                }
            }
        }
    }

    /** M25：按序全启 sshd -> mux -> relay -> gateway -> tunnel */
    fun startAllOrdered(): List<Pair<ManagedServiceId, Result<Unit>>> =
        ManagedServiceId.START_ORDER.map { id -> id to startOne(id) }

    /** M25：反序全停 tunnel -> gateway -> relay -> mux -> sshd */
    fun stopAllReverse(): List<Pair<ManagedServiceId, Result<Unit>>> =
        ManagedServiceId.STOP_ORDER.map { id -> id to stopOne(id) }

    fun startOne(id: ManagedServiceId): Result<Unit> {
        if (id == ManagedServiceId.SSHD) {
            return runtime.startSshdService()
        }
        val (cmd, workDir) = if (commandLaunchProvider != null) {
            val spec = commandLaunchProvider.invoke(id).getOrElse { return Result.failure(it) }
            spec.command to spec.workDir
        } else {
            if (id == ManagedServiceId.TUNNEL) {
                singBoxManager.verifyBinaryHash().onFailure { return Result.failure(it) }
            }
            val staticCmd = commandConfigs[id]
                ?: return Result.failure(IllegalStateException("Missing command configuration for ${id.id}"))
            staticCmd to null
        }
        return runtime.startManagedProcess(id, cmd, workDir).map { pid ->
            writePidRecord(
                PidRecord(
                    name = id.id,
                    pid = pid,
                    commandLine = cmd.joinToString(" "),
                    startedAt = Instant.now().toString(),
                ),
            )
        }
    }

    fun stopOne(id: ManagedServiceId): Result<Unit> {
        if (id == ManagedServiceId.SSHD) {
            return runtime.stopSshdService()
        }
        val (rec, alive) = reclaimPidRecord(id)
        val res = if (rec != null && alive) runtime.stopProcessTree(rec.pid) else Result.success(Unit)
        runCatching { Files.deleteIfExists(pidFileFor(id)) }
        return res
    }

    /** M28：卸载清理——停掉托管服务、备份并删除生成的 sing-box 配置，保留用户导入原文件 */
    fun uninstallCleanup(): Result<Unit> = runCatching {
        stopAllReverse()
        val gen = singBoxManager.generatedConfigPath
        if (Files.isRegularFile(gen)) {
            val backup = gen.resolveSibling("sing-box-generated.backup.json")
            Files.copy(gen, backup, java.nio.file.StandardCopyOption.REPLACE_EXISTING)
            Files.deleteIfExists(gen)
        }
    }

    companion object {
        fun defaultPidDir(): Path {
            val localApp = System.getenv("LOCALAPPDATA") ?: "."
            return Path.of(localApp, "desktop-verbs-panel", "pids")
        }
    }
}
