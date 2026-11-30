package panel.sysops

import panel.audit.AuditRecord
import panel.audit.PanelAuditWriter
import panel.proxy.SingBoxManager
import panel.services.ManagedServiceId
import panel.services.ServiceManager
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.security.MessageDigest
import java.util.Base64
import java.util.UUID

sealed class SysOpResult {
    data class Success(val message: String, val detail: String = "") : SysOpResult()
    data class Rejected(val status: String, val code: String, val message: String) : SysOpResult()
}

data class SshKeyEntry(
    val keyType: String,
    val fingerprintSha256: String,
    val comment: String,
    val rawLine: String,
)

interface ElevatedSubprocessRunner {
    fun runConsolePasswordSetup(
        dvKeysPath: Path,
        apiKeysPath: Path?,
        pythonExe: String = "python",
        workDir: Path? = null,
    ): Result<Unit>
    fun runSshKeyWriteElevated(targetFile: Path, updatedLines: List<String>, confirmSummary: String): Result<Unit>
}

class WindowsUacRunner : ElevatedSubprocessRunner {
    override fun runConsolePasswordSetup(
        dvKeysPath: Path,
        apiKeysPath: Path?,
        pythonExe: String,
        workDir: Path?,
    ): Result<Unit> = runCatching {
        val pyEscaped = pythonExe.replace("'", "''")
        val dvKeysAbs = dvKeysPath.toAbsolutePath().toString()
        val keysArg = if (apiKeysPath != null) "--keys \"${apiKeysPath.toAbsolutePath()}\" " else ""
        val argStr = "\"$dvKeysAbs\" ${keysArg}console-password".replace("'", "''")
        val wdPart = if (workDir != null) {
            "-WorkingDirectory '${workDir.toAbsolutePath().toString().replace("'", "''")}' "
        } else {
            ""
        }
        val psCmd = "\$proc = Start-Process -FilePath '$pyEscaped' $wdPart-Verb RunAs -Wait -PassThru -ArgumentList '$argStr'; exit \$proc.ExitCode"
        val p = ProcessBuilder("powershell", "-NoProfile", "-Command", psCmd).start()
        val rc = p.waitFor()
        require(rc == 0) { "UAC console-password exited with $rc" }
    }

    override fun runSshKeyWriteElevated(targetFile: Path, updatedLines: List<String>, confirmSummary: String): Result<Unit> = runCatching {
        val tmp = Files.createTempFile("dv-ssh-keys-", ".txt")
        try {
            Files.write(tmp, updatedLines, StandardCharsets.UTF_8)
            // 由受保护侧弹出确认提示（包含真实参数与算出的指纹），面板自身确认不算数（M30）
            val escapedSummary = confirmSummary.replace("'", "''")
            val psScript = """
                Add-Type -AssemblyName PresentationFramework
                ${'$'}ans = [System.Windows.MessageBox]::Show('$escapedSummary', 'desktop-verbs 受保护 SSH 操作确认', 'YesNo', 'Warning')
                if (${'$'}ans -ne 'Yes') { exit 2 }
                Copy-Item -LiteralPath '${tmp.toAbsolutePath()}' -Destination '${targetFile.toAbsolutePath()}' -Force
            """.trimIndent()
            val encoded = Base64.getEncoder().encodeToString(psScript.toByteArray(StandardCharsets.UTF_16LE))
            val p = ProcessBuilder(
                "powershell",
                "-NoProfile",
                "-Command",
                "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -EncodedCommand $encoded'",
            ).start()
            val rc = p.waitFor()
            require(rc == 0) { "Elevated SSH key update rejected or failed (exit=$rc)" }
        } finally {
            Files.deleteIfExists(tmp)
        }
    }
}

class SystemActionExecutor(
    private val auditWriter: PanelAuditWriter,
    private val serviceManager: ServiceManager,
    private val singBoxManager: SingBoxManager,
    private val sshAuthorizedKeysPath: Path = defaultAdminAuthorizedKeysPath(),
    private val uacRunner: ElevatedSubprocessRunner = WindowsUacRunner(),
    private val dvKeysScriptPath: Path = Path.of("bin", "dv-keys.py"),
    private val apiKeysPath: Path? = null,
    private val dvKeysScriptPathProvider: (() -> Result<Path>)? = null,
    private val pythonExecutableProvider: (() -> Result<String>)? = null,
    private val workDirProvider: (() -> Path?)? = null,
) {
    /** M14：拉起提权子进程设置控制台密码（不传明文密码、面板不碰 api-keys.json） */
    fun setupConsolePassword(): SysOpResult {
        val reqId = "sys_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        auditWriter.checkWritable().onFailure {
            return SysOpResult.Rejected("not-executed", "provider_unavailable", "panel-audit.jsonl unwritable: ${it.message}")
        }
        val resolvedDvKeys = if (dvKeysScriptPathProvider != null) {
            dvKeysScriptPathProvider.invoke().getOrElse {
                return SysOpResult.Rejected("not-executed", "invalid_args", it.message ?: "Missing dv-keys.py")
            }
        } else {
            dvKeysScriptPath
        }
        val resolvedPython = if (pythonExecutableProvider != null) {
            pythonExecutableProvider.invoke().getOrElse {
                return SysOpResult.Rejected("not-executed", "invalid_args", it.message ?: "Python >= 3.11 required")
            }
        } else {
            "python"
        }
        val resolvedWorkDir = workDirProvider?.invoke() ?: resolvedDvKeys.parent?.parent
        val res = uacRunner.runConsolePasswordSetup(resolvedDvKeys, apiKeysPath, resolvedPython, resolvedWorkDir)
        val status = if (res.isSuccess) "success" else "not-executed"
        auditWriter.write(
            AuditRecord(
                op = "console_password_set",
                paramsSummary = "via=dv-keys console-password",
                confirmMethod = "uac_elevated_prompt",
                result = status,
                requestId = reqId,
            ),
        )
        return res.fold(
            onSuccess = { SysOpResult.Success("Console password updated") },
            onFailure = { SysOpResult.Rejected("not-executed", "denied", it.message ?: "UAC failed") },
        )
    }

    /** M18 / M30：列出管理员 authorized_keys（只读，Medium 权限无权读取时安全降级为空列表不闪退） */
    fun listSshKeys(): List<SshKeyEntry> {
        return runCatching {
            if (!Files.isRegularFile(sshAuthorizedKeysPath)) return emptyList()
            Files.readAllLines(sshAuthorizedKeysPath, StandardCharsets.UTF_8)
                .mapNotNull { parseSshPublicKey(it).getOrNull() }
        }.getOrElse { emptyList() }
    }

    /** M18 / M30：添加 SSH 公钥（校验单行格式 + 计算指纹 + 查重 + 受保护上下文确认写） */
    fun addSshKey(publicKeyLine: String, commentOverride: String = ""): SysOpResult {
        val reqId = "sys_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        auditWriter.checkWritable().onFailure {
            return SysOpResult.Rejected("not-executed", "provider_unavailable", "panel-audit.jsonl unwritable: ${it.message}")
        }
        val parsed = parseSshPublicKey(publicKeyLine, commentOverride).getOrElse {
            return SysOpResult.Rejected("not-executed", "invalid_args", it.message ?: "Invalid SSH public key")
        }
        val existing = if (Files.isRegularFile(sshAuthorizedKeysPath)) {
            Files.readAllLines(sshAuthorizedKeysPath, StandardCharsets.UTF_8).filter { it.isNotBlank() }
        } else {
            emptyList()
        }
        val existingEntries = existing.mapNotNull { parseSshPublicKey(it).getOrNull() }
        if (existingEntries.any { it.fingerprintSha256 == parsed.fingerprintSha256 }) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "Duplicate SSH key (${parsed.fingerprintSha256})")
        }

        val confirmSummary = "操作: ssh_key_add\n目标文件: $sshAuthorizedKeysPath\n指纹: ${parsed.fingerprintSha256}\n注释: ${parsed.comment}"
        val res = uacRunner.runSshKeyWriteElevated(sshAuthorizedKeysPath, existing + parsed.rawLine, confirmSummary)
        val status = if (res.isSuccess) "success" else "not-executed"
        auditWriter.write(
            AuditRecord(
                op = "ssh_key_add",
                paramsSummary = "fingerprint=${parsed.fingerprintSha256}, comment=${parsed.comment}",
                confirmMethod = "uac_protected_dialog",
                result = status,
                requestId = reqId,
            ),
        )
        return res.fold(
            onSuccess = { SysOpResult.Success("SSH key added", parsed.fingerprintSha256) },
            onFailure = { SysOpResult.Rejected("not-executed", "denied", it.message ?: "Elevated write failed") },
        )
    }

    /** M30：删除 SSH 公钥（按指纹或注释唯一命中） */
    fun removeSshKey(fingerprintOrComment: String): SysOpResult {
        val reqId = "sys_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        auditWriter.checkWritable().onFailure {
            return SysOpResult.Rejected("not-executed", "provider_unavailable", "panel-audit.jsonl unwritable: ${it.message}")
        }
        val query = fingerprintOrComment.trim()
        if (query.isEmpty()) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "Missing fingerprint or comment")
        }
        val existing = if (Files.isRegularFile(sshAuthorizedKeysPath)) {
            Files.readAllLines(sshAuthorizedKeysPath, StandardCharsets.UTF_8).filter { it.isNotBlank() }
        } else {
            emptyList()
        }
        val matches = existing.filter { line ->
            val parsed = parseSshPublicKey(line).getOrNull() ?: return@filter false
            parsed.fingerprintSha256 == query || parsed.comment == query
        }
        if (matches.size != 1) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "Must uniquely match 1 SSH key, matched ${matches.size}")
        }
        val targetEntry = parseSshPublicKey(matches.first()).getOrThrow()
        val updated = existing.filterNot { it == matches.first() }
        val confirmSummary = "操作: ssh_key_remove\n目标文件: $sshAuthorizedKeysPath\n指纹: ${targetEntry.fingerprintSha256}\n注释: ${targetEntry.comment}"
        val res = uacRunner.runSshKeyWriteElevated(sshAuthorizedKeysPath, updated, confirmSummary)
        val status = if (res.isSuccess) "success" else "not-executed"
        auditWriter.write(
            AuditRecord(
                op = "ssh_key_remove",
                paramsSummary = "fingerprint=${targetEntry.fingerprintSha256}",
                confirmMethod = "uac_protected_dialog",
                result = status,
                requestId = reqId,
            ),
        )
        return res.fold(
            onSuccess = { SysOpResult.Success("SSH key removed", targetEntry.fingerprintSha256) },
            onFailure = { SysOpResult.Rejected("not-executed", "denied", it.message ?: "Elevated remove failed") },
        )
    }

    /** M31：service_start / service_stop / service_restart（只限 sshd） */
    fun executeServiceAction(action: String, serviceName: String): SysOpResult {
        val reqId = "sys_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        if (!serviceName.equals("sshd", ignoreCase = true)) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "service_* whitelist only allows sshd")
        }
        if (action !in setOf("service_start", "service_stop", "service_restart")) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "Unknown service action: $action")
        }
        auditWriter.checkWritable().onFailure {
            return SysOpResult.Rejected("not-executed", "provider_unavailable", "panel-audit.jsonl unwritable: ${it.message}")
        }
        val res = when (action) {
            "service_start" -> serviceManager.startOne(ManagedServiceId.SSHD)
            "service_stop" -> serviceManager.stopOne(ManagedServiceId.SSHD)
            else -> serviceManager.stopOne(ManagedServiceId.SSHD).fold(
                onSuccess = { serviceManager.startOne(ManagedServiceId.SSHD) },
                onFailure = { Result.failure(it) },
            )
        }
        auditWriter.write(
            AuditRecord(
                op = action,
                paramsSummary = "service=sshd",
                confirmMethod = "uac_service_dialog",
                result = if (res.isSuccess) "success" else "not-executed",
                requestId = reqId,
            ),
        )
        return res.fold(
            onSuccess = { SysOpResult.Success("$action sshd ok") },
            onFailure = { SysOpResult.Rejected("not-executed", "provider_unavailable", it.message ?: "sshd failed") },
        )
    }

    /** M32：process_start / process_stop / process_restart（只限 mux / relay / gateway / sing-box(tunnel)） */
    fun executeProcessAction(action: String, processName: String): SysOpResult {
        val reqId = "sys_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        val normalized = processName.trim().lowercase()
        if (normalized !in ManagedServiceId.PROCESS_NAMES) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "process_* whitelist rejects $processName")
        }
        if (action !in setOf("process_start", "process_stop", "process_restart")) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "Unknown process action: $action")
        }
        auditWriter.checkWritable().onFailure {
            return SysOpResult.Rejected("not-executed", "provider_unavailable", "panel-audit.jsonl unwritable: ${it.message}")
        }
        val svcId = when (normalized) {
            "mux" -> ManagedServiceId.MUX
            "relay" -> ManagedServiceId.RELAY
            "gateway" -> ManagedServiceId.GATEWAY
            else -> ManagedServiceId.TUNNEL
        }
        val res = when (action) {
            "process_start" -> serviceManager.startOne(svcId)
            "process_stop" -> serviceManager.stopOne(svcId)
            else -> serviceManager.stopOne(svcId).fold(
                onSuccess = { serviceManager.startOne(svcId) },
                onFailure = { Result.failure(it) },
            )
        }
        auditWriter.write(
            AuditRecord(
                op = action,
                paramsSummary = "process=${svcId.id}",
                confirmMethod = "uac_or_admin_process_confirm",
                result = if (res.isSuccess) "success" else "not-executed",
                requestId = reqId,
            ),
        )
        return res.fold(
            onSuccess = { SysOpResult.Success("$action ${svcId.id} ok") },
            onFailure = { SysOpResult.Rejected("not-executed", "provider_unavailable", it.message ?: "process action failed") },
        )
    }

    /** M33：proxy_node_switch（节点列表唯一来源 = 当前生效配置） */
    fun switchProxyNode(nodeTag: String): SysOpResult {
        val reqId = "sys_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        auditWriter.checkWritable().onFailure {
            return SysOpResult.Rejected("not-executed", "provider_unavailable", "panel-audit.jsonl unwritable: ${it.message}")
        }
        val cfg = singBoxManager.readCurrentConfig()
            ?: return SysOpResult.Rejected("not-executed", "invalid_args", "No active sing-box config")
        if (cfg.nodes.none { it.tag == nodeTag }) {
            return SysOpResult.Rejected("not-executed", "invalid_args", "Node $nodeTag not in active config")
        }
        val updated = cfg.copy(selectedNode = nodeTag)
        val res = singBoxManager.writeNormalizedConfig(updated)
        auditWriter.write(
            AuditRecord(
                op = "proxy_node_switch",
                paramsSummary = "node=$nodeTag",
                confirmMethod = "panel_confirm",
                result = if (res.isSuccess) "success" else "not-executed",
                requestId = reqId,
            ),
        )
        return res.fold(
            onSuccess = { SysOpResult.Success("Switched proxy node to $nodeTag") },
            onFailure = { SysOpResult.Rejected("not-executed", "provider_unavailable", it.message ?: "switch failed") },
        )
    }

    /** M29：拒绝任何表外系统动作 / 通用 shell */
    fun rejectUnknownSystemAction(op: String): SysOpResult =
        SysOpResult.Rejected("not-executed", "invalid_args", "System action $op is not in M30-M33 whitelist")

    companion object {
        fun defaultAdminAuthorizedKeysPath(): Path {
            val programData = System.getenv("ProgramData") ?: "C:\\ProgramData"
            return Path.of(programData, "ssh", "administrators_authorized_keys")
        }

        fun parseSshPublicKey(line: String, commentOverride: String = ""): Result<SshKeyEntry> = runCatching {
            val trimmed = line.trim()
            require(trimmed.isNotEmpty() && !trimmed.contains('\n') && !trimmed.contains('\r')) {
                "SSH key must be a single non-empty line"
            }
            val parts = trimmed.split(Regex("\\s+"), limit = 3)
            require(parts.size >= 2) { "Invalid SSH public key format" }
            val keyType = parts[0]
            require(keyType in setOf("ssh-ed25519", "ssh-rsa")) {
                "Unsupported SSH key type $keyType (allowed: ssh-ed25519, ssh-rsa)"
            }
            val decoded = Base64.getDecoder().decode(parts[1])
            require(decoded.size >= 16) { "Invalid SSH key blob" }
            val sha256 = Base64.getEncoder().withoutPadding().encodeToString(
                MessageDigest.getInstance("SHA-256").digest(decoded),
            )
            val fingerprint = "SHA256:$sha256"
            val comment = commentOverride.trim().ifEmpty { parts.getOrNull(2).orEmpty().trim() }
            val finalLine = if (comment.isNotEmpty()) "$keyType ${parts[1]} $comment" else "$keyType ${parts[1]}"
            SshKeyEntry(keyType = keyType, fingerprintSha256 = fingerprint, comment = comment, rawLine = finalLine)
        }
    }
}
