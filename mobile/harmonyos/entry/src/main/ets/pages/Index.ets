import { webview } from '@kit.ArkWeb';
import { url } from '@kit.ArkTS';
import { preferences } from '@kit.ArkData';

@Entry
@Component
struct Index {
  @State address: string = '';
  @State allowHttp: boolean = false;
  @State opened: boolean = false;
  @State error: string = '';
  private origin: string = '';
  private controller: webview.WebviewController = new webview.WebviewController();
  private store: preferences.Preferences | undefined = undefined;

  aboutToAppear(): void {
    const context = this.getUIContext().getHostContext();
    if (context) {
      try {
        this.store = preferences.getPreferencesSync(context, { name: 'controller' });
        this.address = this.store.getSync('origin', '') as string;
      } catch (_) { this.error = '读取连接地址失败：请重新输入。'; }
    }
  }

  private privateHost(host: string): boolean {
    if (host === 'localhost') return true;
    if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(host)) return false;
    const parts: number[] = host.split('.').map((part: string): number => Number(part));
    if (parts.some((part: number): boolean => part > 255)) return false;
    return parts[0] === 10 || parts[0] === 127 ||
      (parts[0] === 192 && parts[1] === 168) ||
      (parts[0] === 172 && parts[1] >= 16 && parts[1] <= 31) ||
      (parts[0] === 100 && parts[1] >= 64 && parts[1] <= 127);
  }

  private connect(): void {
    try {
      const parsed = new url.URL(this.address.trim());
      if ((parsed.protocol !== 'https:' && parsed.protocol !== 'http:') || !parsed.hostname ||
        parsed.username || parsed.password || parsed.search || parsed.hash ||
        (parsed.pathname !== '/' && parsed.pathname !== '') ||
        (parsed.port !== '' && (Number(parsed.port) < 1 || Number(parsed.port) > 65535))) {
        this.error = '连接主控失败：地址不完整，不能包含路径、凭证或查询参数。';
        return;
      }
      if (parsed.protocol === 'http:' && (!this.allowHttp || !this.privateHost(parsed.hostname))) {
        this.error = '连接主控失败：HTTP 仅允许已勾选的可信私网 IPv4 地址。';
        return;
      }
      this.origin = parsed.origin;
      this.store?.putSync('origin', this.origin);
      this.store?.flush().catch(() => {});
      this.error = '';
      this.opened = true;
    } catch (_) { this.error = '连接主控失败：地址格式不正确，请填写 http:// 或 https:// 开头的地址。'; }
  }

  private allowed(target: string): boolean {
    try {
      const parsed = new url.URL(target);
      return parsed.origin === this.origin && !parsed.username && !parsed.password;
    } catch (_) { return false; }
  }

  onBackPress(): boolean {
    if (!this.opened) return false;
    this.controller.runJavaScript('Boolean(window.ExperimentMobileBack && window.ExperimentMobileBack())')
      .then((handled: string) => { if (handled !== 'true') this.opened = false; })
      .catch(() => { this.opened = false; });
    return true;
  }

  build() {
    Column() {
      if (!this.opened) {
        Scroll() {
          Column({ space: 16 }) {
            Text('ExLab Monitor · 移动监控').fontSize(25).fontWeight(FontWeight.Bold).fontColor($r('app.color.brand_primary'))
            Text('填写手机能够访问的主控地址。连接后，输入主控签发的移动凭证。').fontSize(14).fontColor($r('app.color.text_2'))
            TextInput({ text: this.address, placeholder: 'https://你的主控地址' })
              .type(InputType.Normal).height(48).fontSize(14)
              .fontColor($r('app.color.text')).placeholderColor($r('app.color.text_3'))
              .backgroundColor($r('app.color.surface_2')).borderRadius(9)
              .border({ width: 1, color: $r('app.color.border') })
              .padding({ left: 16, right: 16 })
              .onChange((value: string) => { this.address = value; })
            Row({ space: 8 }) {
              Checkbox({ name: 'private-http' }).select(this.allowHttp)
                .selectedColor($r('app.color.brand_primary')).unselectedColor($r('app.color.border_strong'))
                .onChange((value: boolean) => { this.allowHttp = value; })
              Text('允许连接可信私网中的 HTTP 地址').fontSize(14).fontColor($r('app.color.text_2')).layoutWeight(1)
            }.width('100%').height(48)
            if (this.error) { Text(this.error).fontColor($r('app.color.danger')).fontSize(14) }
            Button('连接主控')
              .type(ButtonType.Normal).width('100%').height(48).borderRadius(9)
              .fontSize(16).fontWeight(FontWeight.Medium)
              .fontColor($r('app.color.brand_on')).backgroundColor($r('app.color.brand_primary'))
              .stateStyles({
                pressed: { backgroundColor: $r('app.color.brand_active') },
                disabled: { backgroundColor: $r('app.color.surface_3'), fontColor: $r('app.color.text_3') }
              })
              .onClick(() => { this.connect(); })
            Text('HarmonyOS 6 · Android 共用移动界面').fontSize(12).fontColor($r('app.color.text_3'))
          }.padding(24).width('100%').alignItems(HorizontalAlign.Start)
        }.layoutWeight(1)
      } else {
        Row({ space: 12 }) {
          Button('更换主控')
            .type(ButtonType.Normal).height(48).borderRadius(9).fontSize(14)
            .fontColor($r('app.color.brand_primary')).backgroundColor($r('app.color.surface'))
            .border({ width: 1, color: $r('app.color.border') })
            .stateStyles({ pressed: { backgroundColor: $r('app.color.brand_soft') } })
            .onClick(() => { this.opened = false; this.error = ''; })
          Button('重新加载')
            .type(ButtonType.Normal).height(48).borderRadius(9).fontSize(14)
            .fontColor($r('app.color.brand_primary')).backgroundColor($r('app.color.surface'))
            .border({ width: 1, color: $r('app.color.border') })
            .stateStyles({ pressed: { backgroundColor: $r('app.color.brand_soft') } })
            .onClick(() => { this.error = ''; this.controller.loadUrl(this.origin + '/mobile/'); })
        }.padding(8).width('100%').backgroundColor($r('app.color.surface'))
        Divider().color($r('app.color.divider'))
        Text(this.error || this.origin).fontSize(12)
          .fontColor(this.error ? $r('app.color.danger') : $r('app.color.text_3')).padding(8)
        Web({ src: this.origin + '/mobile/', controller: this.controller })
          .javaScriptAccess(true)
          .domStorageAccess(true)
          .fileAccess(false)
          .mixedMode(MixedMode.None)
          .onLoadIntercept((event) => { return event ? !this.allowed(event.data.getRequestUrl()) : true; })
          .onErrorReceive((event) => {
            if (event && event.request.isMainFrame()) this.error = '加载失败：无法连接主控，请检查服务、网络和 HTTPS 证书，然后点击重新加载。';
          })
          .onHttpErrorReceive((event) => {
            if (event && event.request.isMainFrame()) this.error = '加载失败：主控返回错误，请确认已升级到支持移动监控的版本。';
          })
          .width('100%').layoutWeight(1)
      }
    }.width('100%').height('100%').backgroundColor($r('app.color.bg'))
  }
}
