package panel.proxy

import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import java.net.URI
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.security.MessageDigest
import java.util.Base64

@Serializable
data class ProxyNode(
    val tag: String,
    val protocol: String,
    val server: String,
    val port: Int,
    val credential: String,
    val method: String = "",
)

@Serializable
data class NormalizedSingBoxConfig(
    val enabled: Boolean = true,
    val listenPort: Int = 10808,
    val selectedNode: String,
    val nodes: List<ProxyNode>,
)

class SingBoxManager(
    val generatedConfigPath: Path = defaultGeneratedConfigPath(),
    var singBoxBinaryPath: Path = defaultBundledBinaryPath(),
    var expectedBinarySha256: String? = null,
) {
    private val json = Json { prettyPrint = true; ignoreUnknownKeys = true }

    /** M35 路 1：导入本机现有 sing-box 配置 */
    fun importFromExistingConfig(sourcePath: Path): Result<NormalizedSingBoxConfig> = runCatching {
        val raw = Files.readString(sourcePath, StandardCharsets.UTF_8)
        val obj = Json.parseToJsonElement(raw).jsonObject
        val outbounds = obj["outbounds"]?.jsonArray
            ?: error("Missing outbounds in sing-box config")
        val nodes = outbounds.mapNotNull { el ->
            val o = el as? JsonObject ?: return@mapNotNull null
            val type = o["type"]?.jsonPrimitive?.content.orEmpty()
            if (type in setOf("direct", "block", "dns", "selector", "urltest")) return@mapNotNull null
            val tag = o["tag"]?.jsonPrimitive?.content.orEmpty()
            val server = o["server"]?.jsonPrimitive?.content.orEmpty()
            val port = o["server_port"]?.jsonPrimitive?.intOrNull ?: 0
            val cred = o["password"]?.jsonPrimitive?.content
                ?: o["uuid"]?.jsonPrimitive?.content
                ?: ""
            val method = o["method"]?.jsonPrimitive?.content.orEmpty()
            if (tag.isEmpty() || server.isEmpty() || port !in 1..65535) return@mapNotNull null
            ProxyNode(tag = tag, protocol = type, server = server, port = port, credential = cred, method = method)
        }
        require(nodes.isNotEmpty()) { "No usable proxy outbounds found in $sourcePath" }
        NormalizedSingBoxConfig(selectedNode = nodes.first().tag, nodes = nodes)
    }

    /** M35 路 2：粘贴节点分享链接 / 订阅文本 */
    fun parseShareLinks(rawInput: String): Result<NormalizedSingBoxConfig> = runCatching {
        val decoded = if (!rawInput.contains("://")) {
            runCatching { String(Base64.getDecoder().decode(rawInput.trim()), StandardCharsets.UTF_8) }
                .getOrDefault(rawInput)
        } else {
            rawInput
        }
        val lines = decoded.lines().map { it.trim() }.filter { it.isNotEmpty() }
        val nodes = lines.mapIndexed { idx, line -> parseSingleUri(line, idx + 1) }
        require(nodes.isNotEmpty()) { "No valid proxy links found" }
        NormalizedSingBoxConfig(selectedNode = nodes.first().tag, nodes = nodes)
    }

    /** M35 路 3：手动填表校验 */
    fun fromManualNode(node: ProxyNode): Result<NormalizedSingBoxConfig> = runCatching {
        require(node.tag.isNotBlank()) { "Node tag required" }
        require(node.protocol.lowercase() in setOf("shadowsocks", "vless", "trojan", "socks", "http")) {
            "Unsupported protocol: ${node.protocol}"
        }
        require(node.server.isNotBlank()) { "Server required" }
        require(node.port in 1..65535) { "Port must be 1..65535" }
        val proto = node.protocol.lowercase()
        if (proto !in setOf("socks", "http")) {
            require(node.credential.isNotBlank()) { "Credential required" }
        }
        NormalizedSingBoxConfig(
            selectedNode = node.tag.trim(),
            nodes = listOf(node.copy(tag = node.tag.trim(), protocol = proto, server = node.server.trim())),
        )
    }

    /** M36：三路汇合输出规范化、等价的 sing-box 配置 */
    fun writeNormalizedConfig(cfg: NormalizedSingBoxConfig): Result<Path> = runCatching {
        require(cfg.nodes.isNotEmpty()) { "Node pool cannot be empty (no direct fallback)" }
        require(cfg.nodes.any { it.tag == cfg.selectedNode }) { "selectedNode must exist in nodes" }
        Files.createDirectories(generatedConfigPath.parent)
        Files.writeString(generatedConfigPath, json.encodeToString(cfg), StandardCharsets.UTF_8)
        generatedConfigPath
    }

    val runtimeConfigPath: Path
        get() = generatedConfigPath.resolveSibling("sing-box-runtime.json")

    fun readCurrentConfig(): NormalizedSingBoxConfig? {
        if (!Files.isRegularFile(generatedConfigPath)) return null
        return runCatching {
            json.decodeFromString<NormalizedSingBoxConfig>(Files.readString(generatedConfigPath, StandardCharsets.UTF_8))
        }.getOrNull()
    }

    /** M33：节点列表唯一来源 = 当前生效配置的出站节点集合 */
    fun availableNodeTags(): List<String> = readCurrentConfig()?.nodes?.map { it.tag } ?: emptyList()

    fun mergeNodes(incoming: NormalizedSingBoxConfig): Result<NormalizedSingBoxConfig> = runCatching {
        val existing = readCurrentConfig()
        val byTag = linkedMapOf<String, ProxyNode>()
        existing?.nodes?.forEach { byTag[it.tag] = it }
        incoming.nodes.forEach { byTag[it.tag] = it }
        val mergedNodes = byTag.values.toList()
        require(mergedNodes.isNotEmpty()) { "Node pool cannot be empty" }
        val selected = existing?.selectedNode?.takeIf { tag -> mergedNodes.any { it.tag == tag } }
            ?: incoming.selectedNode
        val merged = NormalizedSingBoxConfig(
            enabled = existing?.enabled ?: incoming.enabled,
            listenPort = existing?.listenPort ?: incoming.listenPort,
            selectedNode = selected,
            nodes = mergedNodes,
        )
        writeNormalizedConfig(merged).getOrThrow()
        merged
    }

    fun removeNode(tag: String): Result<Unit> = runCatching {
        val existing = readCurrentConfig() ?: error("No active sing-box config")
        val remaining = existing.nodes.filterNot { it.tag == tag }
        if (remaining.isEmpty()) {
            Files.deleteIfExists(generatedConfigPath)
            Files.deleteIfExists(runtimeConfigPath)
        } else {
            val nextSelected = if (existing.selectedNode == tag) remaining.first().tag else existing.selectedNode
            writeNormalizedConfig(existing.copy(selectedNode = nextSelected, nodes = remaining)).getOrThrow()
        }
    }

    /** 生成标准 sing-box 运行配置（禁止 direct 兜底） */
    fun writeRuntimeConfig(): Result<Path> = runCatching {
        val cfg = readCurrentConfig()
            ?: error("Missing sing-box config file: ${generatedConfigPath.toAbsolutePath()}")
        val node = cfg.nodes.firstOrNull { it.tag == cfg.selectedNode }
            ?: error("Selected node '${cfg.selectedNode}' not found")
        val outbound = buildJsonObject {
            put("type", node.protocol)
            put("tag", node.tag)
            put("server", node.server)
            put("server_port", node.port)
            when (node.protocol.lowercase()) {
                "shadowsocks" -> {
                    if (node.method.isNotBlank()) put("method", node.method)
                    put("password", node.credential)
                }
                "vless" -> put("uuid", node.credential)
                "socks", "http" -> {
                    if (node.credential.isNotBlank()) put("password", node.credential)
                }
                else -> put("password", node.credential)
            }
        }
        val rootObj = buildJsonObject {
            put("log", buildJsonObject { put("level", "info") })
            put(
                "inbounds",
                buildJsonArray {
                    add(
                        buildJsonObject {
                            put("type", "mixed")
                            put("tag", "mixed-in")
                            put("listen", "127.0.0.1")
                            put("listen_port", cfg.listenPort)
                        },
                    )
                },
            )
            put(
                "outbounds",
                buildJsonArray {
                    add(outbound)
                    add(buildJsonObject { put("type", "block"); put("tag", "block") })
                },
            )
            put("route", buildJsonObject { put("final", node.tag) })
        }
        Files.createDirectories(runtimeConfigPath.parent)
        Files.writeString(runtimeConfigPath, json.encodeToString(JsonObject.serializer(), rootObj), StandardCharsets.UTF_8)
        runtimeConfigPath
    }

    /** M37：校验捆绑 sing-box 二进制 SHA-256，篡改则报警拒启 */
    fun verifyBinaryHash(): Result<Unit> = runCatching {
        require(Files.isRegularFile(singBoxBinaryPath)) { "sing-box binary missing: $singBoxBinaryPath" }
        val expected = expectedBinarySha256?.trim()?.lowercase()
        if (!expected.isNullOrEmpty()) {
            val actual = sha256File(singBoxBinaryPath)
            require(actual == expected) { "sing-box binary hash mismatch: expected=$expected actual=$actual" }
        }
    }

    private fun parseSingleUri(raw: String, index: Int): ProxyNode {
        val uri = URI.create(raw)
        val scheme = uri.scheme?.lowercase() ?: error("Missing URI scheme")
        val tag = (uri.fragment?.takeIf { it.isNotBlank() } ?: "$scheme-$index")
        return when (scheme) {
            "vless", "trojan" -> {
                val cred = uri.userInfo ?: error("Missing credential")
                val host = uri.host ?: error("Missing host")
                val port = if (uri.port > 0) uri.port else 443
                ProxyNode(tag = tag, protocol = scheme, server = host, port = port, credential = cred)
            }
            "ss" -> {
                val userInfo = uri.userInfo ?: error("Missing ss userinfo")
                val decoded = runCatching { String(Base64.getUrlDecoder().decode(userInfo), StandardCharsets.UTF_8) }
                    .getOrElse { userInfo }
                val parts = decoded.split(":", limit = 2)
                require(parts.size == 2) { "Invalid ss credentials" }
                val host = uri.host ?: error("Missing host")
                val port = if (uri.port > 0) uri.port else error("Missing port")
                ProxyNode(tag = tag, protocol = "shadowsocks", server = host, port = port, credential = parts[1], method = parts[0])
            }
            else -> error("Unsupported URI scheme: $scheme")
        }
    }

    companion object {
        fun defaultGeneratedConfigPath(): Path {
            val envPath = System.getenv("DV_PANEL_SINGBOX_CONFIG")?.trim()
            if (!envPath.isNullOrEmpty()) return Path.of(envPath)
            val localApp = System.getenv("LOCALAPPDATA") ?: "."
            return Path.of(localApp, "desktop-verbs-panel", "sing-box-generated.json")
        }

        fun defaultBundledBinaryPath(): Path {
            val localApp = System.getenv("LOCALAPPDATA") ?: "."
            return Path.of(localApp, "desktop-verbs-panel", "bin", "sing-box.exe")
        }

        fun sha256File(path: Path): String {
            val bytes = Files.readAllBytes(path)
            val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
            return digest.joinToString("") { "%02x".format(it) }
        }
    }
}
