package com.pencilfinely.expmonitor

import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.Settings
import android.view.View
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.core.content.FileProvider
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.Future

class MonitorUpdateDialog(private val activity: Activity) {
    private val executor = Executors.newSingleThreadExecutor()
    private var task: Future<*>? = null
    private var dialog: AlertDialog? = null
    private var release: MonitorRelease? = null
    private var downloaded: Pair<File, String>? = null
    private var pendingInstall = false

    fun show() {
        if (dialog?.isShowing == true) return
        val text = TextView(activity).apply {
            MonitorTheme.body(this, R.color.text)
            text = activity.getString(R.string.update_intro, BuildConfig.VERSION_NAME)
        }
        val progress = ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal).apply {
            visibility = View.GONE
            MonitorTheme.progress(this)
        }
        val content = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val horizontal = MonitorTheme.dp(activity, MonitorTheme.SPACE_XL)
            val vertical = MonitorTheme.dp(activity, MonitorTheme.SPACE_M)
            setPadding(horizontal, vertical, horizontal, vertical)
            addView(text); addView(progress)
        }
        val window = AlertDialog.Builder(activity, R.style.Theme_ExLabMonitor_Dialog).setTitle(R.string.update_title).setView(content)
            .setPositiveButton(R.string.update_check, null).setNeutralButton(R.string.update_export, null).setNegativeButton(R.string.update_later, null).create()
        dialog = window
        window.setOnDismissListener { task?.cancel(true); pendingInstall = false }
        fun ui(action: () -> Unit) { activity.runOnUiThread { if (!activity.isDestroyed && window.isShowing) action() } }
        fun busy(value: Boolean) {
            window.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = !value
            window.getButton(AlertDialog.BUTTON_NEUTRAL).isEnabled = !value && downloaded != null
            progress.visibility = if (value) View.VISIBLE else View.GONE
        }
        fun check() {
            release = null; downloaded = null; busy(true); progress.isIndeterminate = true; text.text = activity.getString(R.string.update_checking)
            task = executor.submit {
                try {
                    val result = MonitorUpdates.check(BuildConfig.VERSION_NAME)
                    ui {
                        release = result; busy(false)
                        text.text = if (result == null) activity.getString(R.string.update_latest, BuildConfig.VERSION_NAME) else activity.getString(R.string.update_available, result.version, result.size / 1048576.0)
                        window.getButton(AlertDialog.BUTTON_POSITIVE).text = activity.getString(if (result == null) R.string.update_recheck else R.string.update_download)
                    }
                } catch (failure: Exception) { ui { busy(false); text.text = failure.message ?: activity.getString(R.string.update_check_failed) } }
            }
        }
        window.setOnShowListener {
            val positive = window.getButton(AlertDialog.BUTTON_POSITIVE)
            val neutral = window.getButton(AlertDialog.BUTTON_NEUTRAL)
            val negative = window.getButton(AlertDialog.BUTTON_NEGATIVE)
            MonitorTheme.dialogButton(positive, true)
            MonitorTheme.dialogButton(neutral, false)
            MonitorTheme.dialogButton(negative, false)
            // Dismiss first, then the secondary action, then the emphasised primary action.
            try {
                (positive.parent as? LinearLayout)?.let { bar ->
                    bar.removeView(negative); bar.removeView(neutral)
                    bar.addView(negative, 0); bar.addView(neutral, 1)
                }
            } catch (_: Exception) { /* keep the platform order when the button bar cannot be reordered */ }
            neutral.isEnabled = false
            neutral.setOnClickListener {
                try {
                    val file = verifiedApk()
                    val uri = FileProvider.getUriForFile(activity, activity.packageName + ".updates", file)
                    activity.startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).apply {
                        type = "application/vnd.android.package-archive"; putExtra(Intent.EXTRA_STREAM, uri)
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    }, activity.getString(R.string.update_export_title)))
                } catch (failure: Exception) { text.text = failure.message ?: activity.getString(R.string.update_export_failed) }
            }
            positive.setOnClickListener {
                if (release == null) check()
                else if (downloaded != null) install()
                else {
                    val selected = release ?: return@setOnClickListener
                    busy(true); progress.isIndeterminate = false; progress.progress = 0; text.text = activity.getString(R.string.update_downloading, selected.version)
                    task = executor.submit {
                        try {
                            val result = MonitorUpdates.download(selected, File(activity.cacheDir, "updates")) { percent -> ui { progress.progress = percent; text.text = activity.getString(R.string.update_progress, selected.version, percent) } }
                            ui {
                                downloaded = result
                                try { verifiedApk(); busy(false); text.text = activity.getString(R.string.update_verified, selected.version); window.getButton(AlertDialog.BUTTON_POSITIVE).text = activity.getString(R.string.update_install) }
                                catch (failure: Exception) { downloaded = null; busy(false); text.text = failure.message ?: activity.getString(R.string.update_verify_failed) }
                            }
                        } catch (failure: Exception) { ui { busy(false); text.text = failure.message ?: activity.getString(R.string.update_download_failed) } }
                    }
                }
            }
            check()
        }
        window.show()
    }

    private fun verifiedApk(): File {
        val selected = release ?: error(activity.getString(R.string.update_need_check))
        val (file, sha256) = downloaded ?: error(activity.getString(R.string.update_need_download))
        MonitorUpdates.verify(file, selected, sha256)
        @Suppress("DEPRECATION")
        val current = activity.packageManager.getPackageInfo(activity.packageName, PackageManager.GET_SIGNING_CERTIFICATES)
        @Suppress("DEPRECATION")
        val apk = activity.packageManager.getPackageArchiveInfo(file.absolutePath, PackageManager.GET_SIGNING_CERTIFICATES) ?: error(activity.getString(R.string.update_unreadable))
        require(apk.packageName == activity.packageName && apk.versionName == selected.version && apk.longVersionCode > current.longVersionCode) { activity.getString(R.string.update_mismatch) }
        val installedSigners = current.signingInfo?.apkContentsSigners?.map { it.toCharsString() }?.toSet().orEmpty()
        val newSigners = apk.signingInfo?.apkContentsSigners?.map { it.toCharsString() }?.toSet().orEmpty()
        require(installedSigners.isNotEmpty() && installedSigners == newSigners) { activity.getString(R.string.update_signature) }
        return file
    }

    private fun install() {
        try {
            val file = verifiedApk()
            if (!activity.packageManager.canRequestPackageInstalls()) {
                AlertDialog.Builder(activity, R.style.Theme_ExLabMonitor_Dialog).setTitle(R.string.install_permission_title)
                    .setMessage(R.string.install_permission_message)
                    .setPositiveButton(R.string.install_open_settings) { _, _ ->
                        try { pendingInstall = true; activity.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + activity.packageName))) }
                        catch (_: Exception) { pendingInstall = false; message(activity.getString(R.string.install_no_settings)) }
                    }.setNegativeButton(R.string.update_later, null).show()
                return
            }
            pendingInstall = false
            val uri = FileProvider.getUriForFile(activity, activity.packageName + ".updates", file)
            activity.startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(uri, "application/vnd.android.package-archive").addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION))
        } catch (_: ActivityNotFoundException) { message(activity.getString(R.string.install_no_installer)) }
        catch (failure: Exception) { message(failure.message ?: activity.getString(R.string.install_start_failed)) }
    }

    private fun message(value: String) {
        AlertDialog.Builder(activity, R.style.Theme_ExLabMonitor_Dialog).setTitle(R.string.message_title).setMessage(value)
            .setPositiveButton(R.string.message_ok, null).show()
    }
    fun resume() {
        if (!pendingInstall) return
        try { if (activity.packageManager.canRequestPackageInstalls()) install() }
        catch (_: Exception) { pendingInstall = false; message(activity.getString(R.string.install_no_check)) }
    }
    fun close() { dialog?.dismiss(); executor.shutdownNow() }
}
