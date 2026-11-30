package panel.audit

import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.nio.file.StandardOpenOption
import java.security.MessageDigest
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

data class AuditRecord(
    val op: String,
    val paramsSummary: String,
    val confirmMethod: String,
    val result: String,
    val requestId: String,
)

class PanelAuditWriter(
    val path: Path = defaultAuditPath(),
) {
    private val lock = Any()

    fun checkWritable(): Result<Unit> = synchronized(lock) {
        runCatching {
            Files.createDirectories(path.parent)
            Files.writeString(
                path,
                "",
                StandardCharsets.UTF_8,
                StandardOpenOption.CREATE,
                StandardOpenOption.APPEND,
            )
            Unit
        }
    }

    fun write(record: AuditRecord): Result<Unit> = synchronized(lock) {
        runCatching {
            Files.createDirectories(path.parent)
            val ts = DateTimeFormatter.ISO_INSTANT.format(Instant.now().atOffset(ZoneOffset.UTC))
            val line = buildJsonObject {
                put("ts", ts)
                put("op", record.op)
                put("params_summary", record.paramsSummary)
                put("confirm_method", record.confirmMethod)
                put("result", record.result)
                put("request_id", record.requestId)
            }.toString()
            Files.writeString(
                path,
                line + "\n",
                StandardCharsets.UTF_8,
                StandardOpenOption.CREATE,
                StandardOpenOption.APPEND,
            )
            Unit
        }
    }

    /** M34：保留期至少 90 天，到期按月归档轮转。 */
    fun rotateIfOlderThan90Days(now: Instant = Instant.now()): Path? = synchronized(lock) {
        if (!Files.exists(path)) return null
        val mtime = Files.getLastModifiedTime(path).toInstant()
        if (mtime.isAfter(now.minusSeconds(90L * 86400L))) return null
        val ym = DateTimeFormatter.ofPattern("yyyy-MM").withZone(ZoneOffset.UTC).format(mtime)
        val archive = path.resolveSibling("panel-audit-$ym.jsonl")
        Files.move(path, archive)
        archive
    }

    companion object {
        fun defaultAuditPath(): Path {
            val localApp = System.getenv("LOCALAPPDATA") ?: "."
            return Path.of(localApp, "desktop-verbs-panel", "panel-audit.jsonl")
        }

        fun sha256Hex(raw: String): String {
            val digest = MessageDigest.getInstance("SHA-256").digest(raw.toByteArray(StandardCharsets.UTF_8))
            return digest.joinToString("") { "%02x".format(it) }
        }
    }
}
