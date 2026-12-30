// Python 桥的两种实现：realApi（真后端）/ mockApi（浏览器预览假数据）
// 拆自原 ui/index.html 第 1292-1385 行（拆分前备份 index.html.bak_before_split_*）

'use strict';

// 绑定相关响应：两条预览路径（注入真 state / 内置假 state）共用一份，
// 验收时用 window.__BIND / window.__BIND_STATUS 注入各分支。
const BIND_SHIMS = {
  auth_bind_status: async () => JSON.parse(JSON.stringify(window.__BIND_STATUS || {bound:false})),
  auth_bind_code: async () => JSON.parse(JSON.stringify(window.__BIND || {
    ok: true, already_bound: false, code: "418302", expires_in: 300, robot_online: true,
    ticket_url: "https://www.cogcraft.top/feedback/?gameid=Wangyingbo",
  })),
};

function realApi(HWD){
  const clone = (o) => JSON.parse(JSON.stringify(o));
  return {
    bootstrap: async () => clone(HWD),
    boot_status: async () => ({booted: true}),
    state: async () => clone(HWD),
    start: async () => ({ok:true}),
    launch: async () => ({ok:true}),
    ...BIND_SHIMS,
    set_variant: async (v) => { HWD.variant = v; return clone(HWD); },
    // 真后端的 state 里 mode 是顶层字段；mock 两个都写，才和真状态同形
    set_mode: async (m) => { HWD.mode = m; (HWD.settings = HWD.settings || {}).mode = m;
                              return clone(HWD); },
    set_memory: async (m) => { if (HWD.memory) HWD.memory.xmx_mb = m; return clone(HWD); },
    set_player: async () => clone(HWD),
    set_auto_join: async () => clone(HWD),
    set_windowed: async () => clone(HWD),
    choose_game_dir: async () => ({cancel:true}),
    set_game_dir: async () => clone(HWD),
    set_server_address: async () => clone(HWD),
    client_error: async () => ({ok:true}),
    dismiss_donate: async () => { HWD.donate_prompt = false; return clone(HWD); },
    reset_settings: async () => clone(HWD),
    finish_onboard: async () => { (HWD.settings = HWD.settings || {}).onboarded = true;
                                  return clone(HWD); },
    benchmark: async () => clone(HWD.bench || {ok:false}),
    poll: async () => ({seq:0, kind:null, data:{}}),
    check_updates_async: async () => ({ok:true}),
    get_update: async () => ({checking:false, update:null}),
    open_download_page: async () => ({ok:true, url:'https://www.cogcraft.top/#download'}),
    // 自更新：浏览器里没法替换自己，默认回「环境不支持」走手动下载；
    // 具体状态由 window.__SU 驱动，好让界面这些分支能被自动测试覆盖
    update_capability: async () => clone((window.__SU || {}).capability
      || {ok:false, reason:'浏览器预览模式不支持自动更新',
          fallback_url:'https://www.cogcraft.top/#download'}),
    prepare_update: async () => {
      const su = (window.__SU = window.__SU || {});
      su.prepareCalls = (su.prepareCalls || 0) + 1;
      return clone(su.prepareResult || {ok:false, fallback:true,
        reason:'浏览器预览模式不支持自动更新',
        fallback_url:'https://www.cogcraft.top/#download'});
    },
    get_update_progress: async () => clone((window.__SU || {}).progress
      || {phase:'idle', pct:0, ready:false, version:'', error:null}),
    apply_update: async () => {
      const su = (window.__SU = window.__SU || {});
      su.applyCalls = (su.applyCalls || 0) + 1;
      return clone(su.applyResult || {ok:false, error:'浏览器预览模式不支持自动更新'});
    },
    // 崩溃日志导出：预览模式没有系统保存框，回一个成功态让 toast / 打开文件夹分支能画出来
    export_crash_log: async () => clone((window.__CRASH_EXPORT || {
      ok:true, name:'cogcraft-crash-20261217-191703.txt',
      path:'/Users/demo/Desktop/cogcraft-crash-20261217-191703.txt'})),
    reveal_file: async () => ({ok:true}),
    // 资源管理 / 注销账号（需求 20261223）：预览态给空列表 & 未开放提示
    list_resources: async () => clone({ok:true, groups:[
      {id:'shaderpacks', label:'光影', path:'', items:[]},
      {id:'resourcepacks', label:'材质包', path:'', items:[]},
      {id:'saves', label:'本地存档', path:'', items:[]}]}),
    import_resource: async () => ({ok:false, cancelled:true}),
    delete_resource: async () => ({ok:false, error:'预览模式不删文件'}),
    auth_delete_account: async () => ({ok:false, error:'注销功能暂未开放（服务端接口未上线）'}),
    auth_cancel_delete: async () => ({ok:false, error:'预览模式不支持取消注销'}),
    auth_warn_ack: async () => ({ok:true})
  };
}

function mockApi(){
  if (window.__REAL_STATE) return realApi(window.__REAL_STATE);
  const HWD = {
    hardware: {
      cpu:{name:"Intel Core i5-12400F", cores:6, threads:12, mhz:4400},
      ram:{total_mb:16384, avail_mb:10000},
      gpu:[{name:"NVIDIA GeForce GTX 1660 SUPER", vram_mb:6144, discrete:true},
           {name:"Intel(R) UHD Graphics 730", vram_mb:128, discrete:false}],
      disk:{type:"SSD", free_mb:131072, drive:"C", count:2, multi:true,
            model:"WDC WDS500G2B0C"}, java:{bits:64, major:21}
    },
    hardware_text: "CPU  Intel Core i5-12400F（12 线程）\n内存 16 GB（可用 9 GB）\n显卡 NVIDIA GeForce GTX 1660 SUPER (6144 MB)\n磁盘 SSD",
    variants: [
      {id:"full", name:"高配版", mods_count:138, min_ram_mb:6144, total_files:138,
       total_bytes:450604655, desc:"完整视觉与体验，光影、远景、界面美化全开"},
      {id:"simple", name:"流畅版", mods_count:120, min_ram_mb:3072, total_files:120,
       total_bytes:421220908, desc:"关掉重负载模组，老电脑和核显也能跑得动"}
    ],
    variant:"full", variant_auto:"full", variant_reason:"硬件满足高配版要求",
    memory:{
      xmx_mb:8192, ceiling_mb:9830, total_ram_mb:16384, avail_ram_mb:10000,
      gc:"G1", warnings:[],
      jvm_args:["-Xms2048M","-Xmx8192M","-XX:+UseG1GC","-XX:+ParallelRefProcEnabled",
        "-XX:MaxGCPauseMillis=200","-XX:G1NewSizePercent=30","-XX:G1HeapRegionSize=8M",
        "-XX:+UseStringDeduplication","-Djava.net.preferIPv4Stack=true"]
    },
    installed: true,
      pending:{files:138, bytes:450604655},
    server:{name:"像素工坊", address:"cogcraft.top:25565", auto_join:true},
    manifest_error:null, offline:false,
    java:{path:"C:\\cogcraft\\runtime\\bin\\java.exe", bundled:true},
    settings:{player_name:"Steve", auto_join:true, variant:"full", memory_mb:null,
               onboarded:true, game_dir:"D:\\CogCraft\\cogcraft-client"},
    // Windows 才显示「资源位置」；截图默认按 Windows 出
    can_choose_dir:true, game_dir_custom:true,
    gamedir_note:"",
    // 预览用：默认未登录（引导第 1 步才会显示登录表单）；加 ?acct=1 模拟已登录看账号胶囊
    auth: (location.search.indexOf('acct=1') >= 0)
      ? {logged_in:true, player_name:"Wangyingbo", uuid:"6da93bbf2c1e3f0a8b4d5c6e7f809a1b"}
      : {logged_in:false},
    modloader:{type:"neoforge", version:"21.1.264"},
    minecraft:{version:"1.21.1"},
    // 官网入口（Phase 3）：真机由后端 state() 从清单 links 下发，这里给预览同一份
    links:{
      home:"https://www.cogcraft.top/",        donate:"https://www.cogcraft.top/thanks.php",
      announce:"https://www.cogcraft.top/announcements.php",
      rules:"https://www.cogcraft.top/rules.php",
      banlist:"https://www.cogcraft.top/banlist.php",
      skin:"https://www.cogcraft.top/skin.php",
      download:"https://www.cogcraft.top/client/",
      feedback:"https://www.cogcraft.top/feedback/"
    },
    // 赞助引导（Phase 6）：默认不弹（真机要看启动次数）。预览加 ?donate=1 直接看卡片
    launch_count: location.search.indexOf('donate=1') >= 0 ? 12 : 3,
    donate_prompt: false,
    // 封禁态预览（需求 20261223 一.1）：加 ?ban=1 看「账号已被封禁」条 + 按钮置灰
    ban: /[?&]ban=1/.test(location.search) ? {
      ban_id:'preview', reason:'使用作弊模组（预览）', level:'L3',
      until: Date.now() + 86400000, permanent:false, player:'Wangyingbo'
    } : null,
    ban_expired: null
  };
  const clone = (o) => JSON.parse(JSON.stringify(o));
  return {
    bootstrap: async () => clone(HWD),
    boot_status: async () => ({booted: true}),
    state: async () => clone(HWD),
    auth_login: async (u) => {
      // 预览封禁态：账号填 banned 即可（真后端由认证服下发同一段文案和 wiped 统计）
      if ((u || "").trim().toLowerCase() === "banned") {
        return clone({ok:false, banned:true,
          error:"您已被封禁，目前禁止您登录账户。并自动删除资源文件以确保安全。",
          wiped:{files:128, bytes:734003200, targets:["mods","config"]}});
      }
      HWD.auth = {logged_in:true, player_name:u || "Wangyingbo", uuid:"6da93bbf2c1e3f0a8b4d5c6e7f809a1b"};
      return clone({ok:true, state: HWD}); },
    auth_register: async (u) => {
      HWD.auth = {logged_in:true, player_name:u || "Wangyingbo", uuid:"6da93bbf2c1e3f0a8b4d5c6e7f809a1b"};
      return clone({ok:true, state: HWD}); },
    auth_logout: async () => { HWD.auth = {logged_in:false}; return clone({ok:true}); },
    // 赞助引导：关掉就落盘「别再来」，mock 里同步改状态才和真后端同形
    dismiss_donate: async () => { HWD.donate_prompt = false; return clone(HWD); },
    copy_text: async () => ({ok:true}),
    open_url: async () => ({ok:true}),
    // 预览/截图里没有真文件管理器，回一个成功态让 toast 分支能画出来
    open_game_folder: async (n) => ({ok:true, label: n === 'shaderpacks' ? '光影' : '材质包',
                                    path: 'C:\\cogcraft\\client\\' + n}),
    ...BIND_SHIMS,
    start: async () => ({ok:true}),
    launch: async () => ({ok:true}),
    set_variant: async (v) => { HWD.variant = v; return clone(HWD); },
    set_memory: async (m) => { HWD.memory.xmx_mb = m; return clone(HWD); },
    // 真后端的 state 里 mode 是顶层字段；mock 两个都写，才和真状态同形
    set_mode: async (m) => { HWD.mode = m; (HWD.settings = HWD.settings || {}).mode = m;
                              return clone(HWD); },
    set_player: async () => clone(HWD),
    set_auto_join: async () => clone(HWD),
    set_windowed: async () => clone(HWD),
    choose_game_dir: async () => ({cancel:true}),
    set_game_dir: async () => clone(HWD),
    set_server_address: async () => clone(HWD),
    client_error: async () => ({ok:true}),
    reset_settings: async () => clone(HWD),
    finish_onboard: async () => { HWD.settings.onboarded = true; return clone(HWD); },
    benchmark: async () => clone(HWD.bench || {ok:false}),
    poll: async () => ({seq:0, kind:null, data:{}}),
    // 浏览器预览：?mock=1&theme=light 看浅色，不带就按深色（和真机默认一致）
    get_theme: async () => ({theme: /[?&]theme=light/.test(location.search) ? 'light' : 'dark'}),
    export_crash_log: async () => clone((window.__CRASH_EXPORT || {
      ok:true, name:'cogcraft-crash-20261217-191703.txt',
      path:'C:\\Users\\demo\\Desktop\\cogcraft-crash-20261217-191703.txt'})),
    reveal_file: async () => ({ok:true}),
    // 资源管理（需求 20261223）：预览态与真后端同形，方便截图/点按走通
    list_resources: async () => clone({ok:true, groups:[
      {id:'shaderpacks', label:'光影', path:'D:\\CogCraft\\cogcraft-client\\shaderpacks',
       items:[{name:'ComplementaryShaders.zip', is_dir:false, size:4294967, mtime:0}]},
      {id:'resourcepacks', label:'材质包', path:'',
       items:[{name:'VanillaTweaks.zip', is_dir:false, size:1048576, mtime:0}]},
      {id:'saves', label:'本地存档', path:'',
       items:[{name:'新的世界', is_dir:true, size:31457280, mtime:0}]}]}),
    import_resource: async (k) => ({ok:true, added:['新文件.zip'], skipped:[],
      list:{ok:true, groups:[{id:k,label:k,path:'',items:[{name:'新文件.zip',is_dir:false,size:1024,mtime:0}]}]}}),
    delete_resource: async () => ({ok:true, list:{ok:true, groups:[]}}),
    auth_delete_account: async () => ({ok:false, error:'注销功能暂未开放（服务端接口未上线）'}),
    auth_cancel_delete: async () => ({ok:false, error:'预览模式不支持取消注销'}),
    auth_warn_ack: async () => ({ok:true})
  };
}
