package com.pencilfinely.expmonitor

import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.StateListDrawable
import android.util.TypedValue
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.ProgressBar
import android.widget.TextView
import androidx.core.content.ContextCompat

/**
 * Design tokens for the native chrome. Every colour is read from res/values[-night]/colors.xml, so the
 * shell follows the system light/dark setting; no hex value is hard-coded in Kotlin.
 */
object MonitorTheme {
    /** Type scale in sp; the shared brief pins the title to 25 sp bold and the body to 14 sp. */
    const val TITLE_SP = 25f
    const val ACTION_SP = 16f
    const val BODY_SP = 14f
    const val CAPTION_SP = 12f

    /** Spacing in dp; the native chrome only uses the 8 / 12 / 16 / 24 / 32 steps. */
    const val SPACE_S = 8
    const val SPACE_M = 12
    const val SPACE_L = 16
    const val SPACE_XL = 24
    const val SPACE_XXL = 32

    /** Every tappable control is at least this tall. */
    const val TOUCH_TARGET = 48
    const val RADIUS_CONTROL = 9

    fun color(context: Context, id: Int): Int = ContextCompat.getColor(context, id)

    fun dp(context: Context, value: Int): Int = (value * context.resources.displayMetrics.density).toInt()

    fun title(view: TextView) {
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, TITLE_SP)
        view.typeface = Typeface.create(Typeface.DEFAULT, Typeface.BOLD)
        view.setTextColor(color(view.context, R.color.brand_primary))
    }

    fun body(view: TextView, colorId: Int = R.color.text) {
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, BODY_SP)
        view.setLineSpacing(0f, 1.55f)
        view.setTextColor(color(view.context, colorId))
    }

    fun caption(view: TextView, colorId: Int = R.color.text_3) {
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, CAPTION_SP)
        view.setTextColor(color(view.context, colorId))
    }

    /** One primary action per group: filled brand button with a pressed and a disabled state. */
    fun primaryButton(button: Button) {
        button.isAllCaps = false
        button.setTextSize(TypedValue.COMPLEX_UNIT_SP, ACTION_SP)
        button.typeface = Typeface.create(Typeface.DEFAULT, Typeface.BOLD)
        button.minWidth = dp(button.context, TOUCH_TARGET)
        button.minHeight = dp(button.context, TOUCH_TARGET)
        button.setPadding(dp(button.context, SPACE_L), dp(button.context, SPACE_M), dp(button.context, SPACE_L), dp(button.context, SPACE_M))
        button.setTextColor(ContextCompat.getColorStateList(button.context, R.color.on_brand))
        button.background = states(button.context, R.color.brand_primary, R.color.brand_active, R.color.surface_3)
    }

    /** Visually quieter action: brand text on a transparent surface that tints while pressed. */
    fun ghostButton(button: Button) {
        button.isAllCaps = false
        button.setTextSize(TypedValue.COMPLEX_UNIT_SP, BODY_SP)
        button.minWidth = dp(button.context, TOUCH_TARGET)
        button.minHeight = dp(button.context, TOUCH_TARGET)
        button.setPadding(dp(button.context, SPACE_L), dp(button.context, SPACE_M), dp(button.context, SPACE_L), dp(button.context, SPACE_M))
        button.setTextColor(ContextCompat.getColorStateList(button.context, R.color.action_primary))
        button.background = states(button.context, android.R.color.transparent, R.color.brand_soft, android.R.color.transparent)
    }

    /** AlertDialog button: text-only emphasis, the primary action keeps the brand colour. */
    fun dialogButton(button: Button, primary: Boolean) {
        button.isAllCaps = false
        button.setTextSize(TypedValue.COMPLEX_UNIT_SP, BODY_SP)
        button.minHeight = dp(button.context, TOUCH_TARGET)
        button.setTextColor(ContextCompat.getColorStateList(button.context, if (primary) R.color.action_primary else R.color.action_secondary))
    }

    /** Address field: hairline border at rest, 2 dp focus ring while editing. */
    fun field(view: EditText) {
        val context = view.context
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, BODY_SP)
        view.setTextColor(color(context, R.color.text))
        view.setHintTextColor(color(context, R.color.text_3))
        view.minHeight = dp(context, TOUCH_TARGET)
        view.setPadding(dp(context, SPACE_L), dp(context, SPACE_M), dp(context, SPACE_L), dp(context, SPACE_M))
        view.background = StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_focused), rounded(context, R.color.surface, R.color.focus_ring, 2))
            addState(intArrayOf(), rounded(context, R.color.surface_2, R.color.border, 1))
        }
    }

    fun checkbox(view: CheckBox) {
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, BODY_SP)
        view.setTextColor(color(view.context, R.color.text_2))
        view.minHeight = dp(view.context, TOUCH_TARGET)
        view.buttonTintList = ContextCompat.getColorStateList(view.context, R.color.checkbox_tint)
    }

    fun progress(view: ProgressBar) {
        val context = view.context
        view.progressTintList = ColorStateList.valueOf(color(context, R.color.brand_primary))
        view.progressBackgroundTintList = ColorStateList.valueOf(color(context, R.color.surface_3))
        view.indeterminateTintList = ColorStateList.valueOf(color(context, R.color.brand_primary))
    }

    private fun states(context: Context, normal: Int, pressed: Int, disabled: Int): StateListDrawable = StateListDrawable().apply {
        addState(intArrayOf(-android.R.attr.state_enabled), rounded(context, disabled, android.R.color.transparent, 0))
        addState(intArrayOf(android.R.attr.state_pressed), rounded(context, pressed, android.R.color.transparent, 0))
        addState(intArrayOf(), rounded(context, normal, android.R.color.transparent, 0))
    }

    private fun rounded(context: Context, fill: Int, stroke: Int, strokeDp: Int) = GradientDrawable().apply {
        shape = GradientDrawable.RECTANGLE
        cornerRadius = dp(context, RADIUS_CONTROL).toFloat()
        setColor(color(context, fill))
        if (strokeDp > 0) setStroke(dp(context, strokeDp), color(context, stroke))
    }
}
