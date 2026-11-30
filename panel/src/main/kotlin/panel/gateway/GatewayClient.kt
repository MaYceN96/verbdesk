package panel.gateway

import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import java.net.URI
import java.net.http.HttpClient
import java.net.http.HttpRequest
import java.net.http.HttpResponse
import java.nio.charset.StandardCharsets
import java.time.Duration

@Serializable
data class ConsoleSession(
    val token: String,
    val expiresAt: String,
)

@Serializable
data class KeyEntryView(
    val id: String,
    val caller: String,
    val scopes: List<String>,
    val fullAccess: Boolean,
    val derivedStatus: String,
    val created: String,
    val note: String,
    val isManager: Boolean?, // null 表示服务端未返回 is_manager（M22 降级显示“无名册信息”）
)

@Serializable
data class ConsoleStateResponse(
    val keys: List<KeyEntryView>,
    val managers: List<String>,
    val brokerOk: Boolean,
    val brokerStatus: String,
    val elevationDialogBusy: Boolean,
    val gatewayAudit: List<Map<String, String>>,
    val brokerAudit: List<Map<String, String>>,
)

sealed class LoginOutcome {
    data class Success(val session: ConsoleSession) : LoginOutcome()
    data class Denied(val retryAfterS: Int? = null) : LoginOutcome()
    data class Error(val message: String) : LoginOutcome()
}

sealed class StateOutcome {
    data class Success(val state: ConsoleStateResponse) : StateOutcome()
    data object Unauthorized : StateOutcome()
    data class Error(val message: String) : StateOutcome()
}

sealed class ActionOutcome {
    data class Receipt(
        val ok: Boolean,
        val verified: Boolean,
        val status: String,
        val errorCode: String?,
        val message: String?,
        val raw: JsonObject,
        val keyId: String? = null,
        val plaintext: String? = null,
    ) : ActionOutcome()
    data object Unauthorized : ActionOutcome()
    data class Rejected(val code: String, val message: String) : ActionOutcome()
}

class GatewayClient(
    hostHeader: String = "127.0.0.1:56202",
    private val baseUrlOverride: String? = null, // 仅用于隔离测试绑定动态端口，Host 头仍严格校验 M10
    private val httpClient: HttpClient = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(3)).build(),
) {
    companion object {
        val ALLOWED_HOSTS: Set<String> = setOf("127.0.0.1:56202", "localhost:56202")
        val ALLOWED_ACTION_VERBS: Set<String> = setOf("keys_create", "keys_revoke", "keys_rotate", "keys_set_scopes")
        private val ALLOWED_ACTION_ARGS: Map<String, Set<String>> = mapOf(
            "keys_create" to setOf("target_caller", "scopes", "note", "caller_timeout_s", "dialog_deadline_s"),
            "keys_revoke" to setOf("key_id", "target_caller", "caller_timeout_s", "dialog_deadline_s"),
            "keys_rotate" to setOf("target_caller", "scopes", "note", "caller_timeout_s", "dialog_deadline_s"),
            "keys_set_scopes" to setOf("key_id", "scopes", "expected_scopes", "caller_timeout_s", "dialog_deadline_s"),
        )
    }

    val host: String = hostHeader.trim().lowercase().also {
        require(it in ALLOWED_HOSTS) { "M10: Host must be 127.0.0.1:56202 or localhost:56202, got $hostHeader" }
    }

    private val baseUrl: String = (baseUrlOverride ?: "http://$host").trimEnd('/')

    // M6：凭据仅存内存，不落盘、不进日志
    @Volatile
    private var currentSession: ConsoleSession? = null

    fun isUnlocked(): Boolean = currentSession != null

    fun clearSession() {
        currentSession = null
    }

    fun login(password: String): LoginOutcome {
        val body = buildJsonObject { put("password", password) }.toString()
        val req = HttpRequest.newBuilder(URI.create("$baseUrl/console/login"))
            .timeout(Duration.ofSeconds(10))
            .header("Content-Type", "application/json; charset=utf-8")
            .POST(HttpRequest.BodyPublishers.ofString(body, StandardCharsets.UTF_8))
            .build()
        val resp = runCatching { httpClient.send(req, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8)) }
            .getOrElse { return LoginOutcome.Error(it.message ?: "network error") }

        val obj = runCatching { Json.parseToJsonElement(resp.body()).jsonObject }.getOrNull()
        if (resp.statusCode() == 401) {
            val retryAfter = obj?.get("retry_after_s")?.jsonPrimitive?.intOrNull
            return LoginOutcome.Denied(retryAfterS = retryAfter)
        }
        if (resp.statusCode() != 200 || obj == null) {
            return LoginOutcome.Error("HTTP ${resp.statusCode()}")
        }
        val token = obj["session"]?.jsonPrimitive?.content.orEmpty()
        val expiresAt = obj["expires_at"]?.jsonPrimitive?.content.orEmpty()
        if (token.isEmpty()) return LoginOutcome.Error("Missing session in response")
        val sess = ConsoleSession(token = token, expiresAt = expiresAt)
        currentSession = sess
        return LoginOutcome.Success(sess)
    }

    fun logout() {
        val sess = currentSession
        currentSession = null
        if (sess == null) return
        val req = HttpRequest.newBuilder(URI.create("$baseUrl/console/logout"))
            .timeout(Duration.ofSeconds(5))
            .header("X-Console-Session", sess.token)
            .POST(HttpRequest.BodyPublishers.noBody())
            .build()
        runCatching { httpClient.send(req, HttpResponse.BodyHandlers.discarding()) }
    }

    fun fetchState(): StateOutcome {
        val sess = currentSession ?: return StateOutcome.Unauthorized
        val req = HttpRequest.newBuilder(URI.create("$baseUrl/console/state"))
            .timeout(Duration.ofSeconds(8))
            .header("X-Console-Session", sess.token)
            .GET()
            .build()
        val resp = runCatching { httpClient.send(req, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8)) }
            .getOrElse { return StateOutcome.Error(it.message ?: "network error") }

        if (resp.statusCode() == 401 || resp.statusCode() == 403) {
            currentSession = null
            return StateOutcome.Unauthorized
        }
        if (resp.statusCode() != 200) {
            return StateOutcome.Error("HTTP ${resp.statusCode()}")
        }
        val obj = runCatching { Json.parseToJsonElement(resp.body()).jsonObject }
            .getOrElse { return StateOutcome.Error("Invalid JSON") }

        val keys = obj["keys"]?.jsonArray?.mapNotNull { el ->
            val k = el as? JsonObject ?: return@mapNotNull null
            KeyEntryView(
                id = k["id"]?.jsonPrimitive?.content.orEmpty(),
                caller = k["caller"]?.jsonPrimitive?.content.orEmpty(),
                scopes = k["scopes"]?.jsonArray?.map { it.jsonPrimitive.content } ?: emptyList(),
                fullAccess = k["full_access"]?.jsonPrimitive?.booleanOrNull ?: false,
                derivedStatus = k["derived_status"]?.jsonPrimitive?.content ?: "active",
                created = k["created"]?.jsonPrimitive?.content.orEmpty(),
                note = k["note"]?.jsonPrimitive?.content.orEmpty(),
                isManager = if (k.containsKey("is_manager")) k["is_manager"]?.jsonPrimitive?.booleanOrNull else null,
            )
        } ?: emptyList()

        val managers = obj["managers"]?.jsonArray?.map { it.jsonPrimitive.content } ?: emptyList()
        val brokerObj = obj["broker"] as? JsonObject
        val brokerOk = brokerObj?.get("ok")?.jsonPrimitive?.booleanOrNull ?: false
        val brokerStatus = (brokerObj?.get("status") as? JsonPrimitive)?.contentOrNull ?: "unknown"
        val dialogBusy = brokerObj?.get("dialog_busy")?.jsonPrimitive?.booleanOrNull ?: false

        fun parseAudit(arr: JsonArray?): List<Map<String, String>> =
            arr?.mapNotNull { el ->
                val o = el as? JsonObject ?: return@mapNotNull null
                o.entries.associate { (k, v) -> k to (v as? JsonPrimitive)?.content.orEmpty() }
            } ?: emptyList()

        return StateOutcome.Success(
            ConsoleStateResponse(
                keys = keys,
                managers = managers,
                brokerOk = brokerOk,
                brokerStatus = brokerStatus,
                elevationDialogBusy = dialogBusy,
                gatewayAudit = parseAudit(obj["gateway_audit"] as? JsonArray),
                brokerAudit = parseAudit(obj["broker_audit"] as? JsonArray),
            ),
        )
    }

    fun invokeAction(verb: String, args: Map<String, JsonElement>, callerTimeoutS: Int = 180): ActionOutcome {
        val sess = currentSession ?: return ActionOutcome.Unauthorized
        if (verb !in ALLOWED_ACTION_VERBS) {
            return ActionOutcome.Rejected("invalid_args", "Unsupported management verb: $verb")
        }
        val allowedKeys = ALLOWED_ACTION_ARGS.getValue(verb)
        val extra = args.keys - allowedKeys
        if (extra.isNotEmpty()) {
            return ActionOutcome.Rejected("invalid_args", "Undefined args fields: $extra")
        }

        val finalArgs = buildJsonObject {
            args.forEach { (k, v) -> put(k, v) }
            if (!args.containsKey("caller_timeout_s")) {
                put("caller_timeout_s", callerTimeoutS)
            }
        }
        val payload = buildJsonObject {
            put("verb", verb)
            put("args", finalArgs)
        }.toString()

        // M9：面板不得在 broker 确认框期限内提前超时断开
        val httpTimeout = Duration.ofSeconds((callerTimeoutS + 15).coerceAtLeast(60).toLong())
        val req = HttpRequest.newBuilder(URI.create("$baseUrl/console/action"))
            .timeout(httpTimeout)
            .header("X-Console-Session", sess.token)
            .header("Content-Type", "application/json; charset=utf-8")
            .POST(HttpRequest.BodyPublishers.ofString(payload, StandardCharsets.UTF_8))
            .build()

        val resp = runCatching { httpClient.send(req, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8)) }
            .getOrElse { return ActionOutcome.Rejected("timeout", it.message ?: "request failed") }

        if (resp.statusCode() == 401 || resp.statusCode() == 403) {
            currentSession = null
            return ActionOutcome.Unauthorized
        }
        val obj = runCatching { Json.parseToJsonElement(resp.body()).jsonObject }
            .getOrElse { return ActionOutcome.Rejected("internal_error", "Invalid JSON receipt") }

        val ok = (obj["ok"] as? JsonPrimitive)?.booleanOrNull ?: false
        val verified = (obj["verified"] as? JsonPrimitive)?.booleanOrNull ?: false
        val resultObj = obj["result"] as? JsonObject
        val status = (resultObj?.get("status") as? JsonPrimitive)?.contentOrNull ?: (if (ok) "success" else "not-executed")
        val keyId = (resultObj?.get("key_id") as? JsonPrimitive)?.contentOrNull
        val plaintext = if (ok && status == "success") {
            (resultObj?.get("plaintext") as? JsonPrimitive)?.contentOrNull?.takeIf { it.isNotEmpty() }
        } else {
            null
        }
        val errObj = obj["error"] as? JsonObject
        val errCode = (errObj?.get("code") as? JsonPrimitive)?.contentOrNull
        val errMsg = (errObj?.get("message") as? JsonPrimitive)?.contentOrNull ?: (obj["message"] as? JsonPrimitive)?.contentOrNull
        return ActionOutcome.Receipt(
            ok = ok,
            verified = verified,
            status = status,
            errorCode = errCode,
            message = errMsg,
            raw = obj,
            keyId = keyId,
            plaintext = plaintext,
        )
    }

    /** M27：/health 是不鉴权存活探针，面板只拿它判存活，不读业务数据。 */
    fun checkHealth(): Pair<Boolean, String> {
        val req = HttpRequest.newBuilder(URI.create("$baseUrl/health"))
            .timeout(Duration.ofSeconds(3))
            .GET()
            .build()
        val resp = runCatching { httpClient.send(req, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8)) }
            .getOrElse { return false to (it.message ?: "unreachable") }
        return (resp.statusCode() == 200) to "HTTP ${resp.statusCode()}"
    }
}
