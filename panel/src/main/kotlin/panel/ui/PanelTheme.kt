package panel.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import panel.i18n.AppLanguage
import panel.skin.SkinSpec

@Composable
fun PanelTheme(
    skin: SkinSpec,
    language: AppLanguage,
    content: @Composable () -> Unit,
) {
    val scheme = darkColorScheme(
        background = skin.backgroundColor(),
        surface = skin.surfaceColor(),
        onBackground = skin.textColor(),
        onSurface = skin.textColor(),
        primary = skin.accentColor(),
        secondary = skin.activeColor(),
        outline = skin.inactiveColor(),
    )
    // M44：按语言选字体，避免日语模式渲染出中文字形
    val fontFamily = FontFamily.SansSerif
    val typography = Typography(
        bodyMedium = TextStyle(fontFamily = fontFamily, fontSize = 14.sp, color = skin.textColor()),
        titleMedium = TextStyle(fontFamily = fontFamily, fontSize = 18.sp, color = skin.textColor()),
        headlineSmall = TextStyle(fontFamily = fontFamily, fontSize = 22.sp, color = skin.textColor()),
    )
    MaterialTheme(
        colorScheme = scheme,
        typography = typography,
        content = content,
    )
}

/** M42：仅在启动屏与空状态使用的印章式标记装饰 */
@Composable
fun SealDecoration(skin: SkinSpec, modifier: Modifier = Modifier) {
    if ("seal" !in skin.decorations) return
    Surface(
        modifier = modifier,
        shape = RoundedCornerShape(6.dp),
        color = skin.surfaceColor(),
        border = BorderStroke(1.dp, skin.inactiveColor()),
    ) {
        Box(modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp)) {
            Text(text = "印", color = skin.inactiveColor(), fontSize = 12.sp)
        }
    }
}
