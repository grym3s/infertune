/* InferTune Studio — Zero-Dependency Multi-Language Pack Engine (8 built-in locales + drop-in JSON community packs) */
(() => {
  const BUILTIN = {
    "en": {
      _label: "English", _short: "EN",
      nav_cockpit: "Cockpit", nav_optimize: "Optimize", nav_telemetry: "Telemetry", nav_hardware: "Hardware", nav_console: "Console",
      theme_obsidian: "Obsidian", theme_titanium: "Titanium",
      hero_junction: "JUNCTION TEMP", hero_power: "PACKAGE POWER",
      sub_edge: "EDGE", sub_mem: "MEM", sub_vcore: "VCORE", sub_load: "LOAD", sub_pwm: "PWM",
      rail_sclk: "CORE SCLK", rail_mclk: "MEM MCLK", rail_vram: "VRAM FOOTPRINT", rail_fan: "TURBINE RPM",
      horizon_title: "TELEMETRY HORIZON", ribbon: "Ribbon", split4: "4-Lane", live: "Live", paused: "Paused", expand: "Expand",
      tune_title: "PRECISION TUNING", reset_stock: "Reset Stock",
      dial_power: "POWER CEILING", dial_volt: "UNDERVOLT OFFSET",
      btn_apply_cap: "Apply Cap", btn_apply_uv: "Apply UV", btn_apply: "Apply", btn_commit: "Commit",
      ruler_sclk: "CORE CLOCK OFFSET", ruler_mclk: "MEMORY CLOCK (MCLK)",
      ppm_title: "AMD POWER PROFILE",
      fan_title: "THERMAL FAN SPLINE", fan_auto: "Auto", fan_pwm: "PWM", fan_curve: "Curve",
      fan_silent: "Silent", fan_balanced: "Balanced", fan_aggressive: "Aggressive", fan_drag_hint: "Drag knots directly",
      opt_title: "INFERENCE OPTIMIZER", opt_mode: "CAMPAIGN MODE", opt_src: "INFERENCE WORKLOAD SOURCE",
      opt_obj: "OBJECTIVE & PERFORMANCE FLOOR", opt_floor: "Min Speed Retained",
      opt_power_sweep: "Power Sweep", opt_uv_bin: "Undervolt Bin", opt_quick_bench: "Quick Bench",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "GPU Shader", opt_src_sim: "Physics Sim",
      opt_obj_eff: "Max tok/s/W", opt_obj_tput: "Max tok/s", opt_obj_cool: "Cool ≤75°C",
      opt_autofind: "↻ Auto-Find", opt_probe: "Probe",
      opt_run_quick: "▶ Run Live Quick Bench", opt_run_campaign: "▶ Run Optimization Campaign", opt_abort: "■ Abort & Restore",
      opt_kpi_peak: "PEAK DECODE", opt_kpi_eff: "BEST EFFICIENCY", opt_kpi_save: "POWER SAVED", opt_kpi_wh: "ENERGY / 1M TOK",
      opt_pareto_title: "PARETO EFFICIENCY FRONTIER", opt_ledger_title: "MEASURED STEP LEDGER",
      opt_adopt_eyebrow: "REVIEW-FIRST OPTIMAL PROPOSAL", opt_save_prof: "Save Profile", opt_save_apply: "Save & Apply", opt_export: "Export JSON",
      hw_title: "DETECTED SILICON & SAFETY TOPOLOGY", hw_refresh: "Refresh",
      vram_title: "LIVE VRAM PROCESS MONITOR", vram_meta: "Zero /dev/dri opens · /proc fdinfo live breakdown",
      vram_empty: "No active AMD GPU VRAM allocations detected.",
      as_title: "AUTO-SWITCH PROCESS RULES", as_meta: "Auto-apply tuning profiles when LLM servers or apps start",
      as_add: "Add Rule", as_proc_ph: "Process (e.g. ferrite-http, llama-server, ollama)",
      as_empty: "No auto-switch rules yet. Add a process name like ferrite-http or llama-server.",
      tel_title: "4-LANE SYNCHRONIZED TELEMETRY STUDIO", back_cockpit: "← Cockpit",
      con_title: "DAEMON STATUS & JSON-RPC v1.0", con_stream: "LIVE EVENT STREAM", con_clear: "Clear", con_exec: "Execute",
      save_prof_title: "SAVE TUNING PROFILE", save_prof_btn: "Save Profile",
      cmdk_ph: "Jump to GPU, profile, language, power cap, theme, or view…",
    },
    "zh-CN": {
      _label: "简体中文", _short: "中文",
      nav_cockpit: "驾驶舱", nav_optimize: "推理优化", nav_telemetry: "实时遥测", nav_hardware: "硬件与显存", nav_console: "控制台",
      theme_obsidian: "黑曜石", theme_titanium: "钛银白",
      hero_junction: "热点温度", hero_power: "整卡功耗",
      sub_edge: "核心", sub_mem: "显存", sub_vcore: "电压", sub_load: "负载", sub_pwm: "风速",
      rail_sclk: "核心频率", rail_mclk: "显存频率", rail_vram: "显存占用", rail_fan: "风扇转速",
      horizon_title: "实时遥测曲线", ribbon: "叠加", split4: "四通道", live: "实时", paused: "已暂停", expand: "全屏",
      tune_title: "精密硬件调校", reset_stock: "恢复出厂",
      dial_power: "功耗墙上限", dial_volt: "降压偏移",
      btn_apply_cap: "应用功耗", btn_apply_uv: "应用降压", btn_apply: "应用", btn_commit: "提交",
      ruler_sclk: "核心频率偏移", ruler_mclk: "显存频率上限 (MCLK)",
      ppm_title: "AMD 电源性能模式",
      fan_title: "风扇温控曲线", fan_auto: "自动", fan_pwm: "定速", fan_curve: "曲线",
      fan_silent: "静音", fan_balanced: "均衡", fan_aggressive: "激进", fan_drag_hint: "直接拖动控制点",
      opt_title: "推理性能与能效优化器", opt_mode: "优化模式", opt_src: "推理负载来源",
      opt_obj: "优化目标与性能底线", opt_floor: "最低速度保留",
      opt_power_sweep: "功耗墙扫描", opt_uv_bin: "降压寻优", opt_quick_bench: "快速测速",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "GPU 着色器", opt_src_sim: "物理模拟",
      opt_obj_eff: "最高 tok/s/W", opt_obj_tput: "最高 tok/s", opt_obj_cool: "低温 ≤75°C",
      opt_autofind: "↻ 自动发现", opt_probe: "检测",
      opt_run_quick: "▶ 运行实时测速", opt_run_campaign: "▶ 启动自动寻优", opt_abort: "■ 中止并还原",
      opt_kpi_peak: "峰值生成速度", opt_kpi_eff: "最佳能效比", opt_kpi_save: "节省功耗", opt_kpi_wh: "百万 Token 耗电",
      opt_pareto_title: "帕累托能效前沿", opt_ledger_title: "实测步进台账",
      opt_adopt_eyebrow: "确认后应用最优方案", opt_save_prof: "保存配置", opt_save_apply: "保存并应用", opt_export: "导出 JSON",
      hw_title: "显卡拓扑与安全状态", hw_refresh: "刷新",
      vram_title: "实时显存进程监控", vram_meta: "零 /dev/dri 唤醒 · /proc fdinfo 实时统计",
      vram_empty: "当前无活跃 AMD 显存占用进程。",
      as_title: "进程自动切换规则", as_meta: "检测到推理服务或应用启动时自动应用对应配置",
      as_add: "添加规则", as_proc_ph: "进程名（如 ferrite-http, llama-server, ollama）",
      as_empty: "暂无规则。可添加 ferrite-http 或 llama-server 实现自动切换。",
      tel_title: "四通道同步遥测分析仪", back_cockpit: "← 返回驾驶舱",
      con_title: "守护进程状态与 JSON-RPC v1.0", con_stream: "实时事件流", con_clear: "清空", con_exec: "执行",
      save_prof_title: "保存调校配置", save_prof_btn: "保存配置",
      cmdk_ph: "搜索显卡、配置、语言、功耗、主题或视图…",
    },
    "ja": {
      _label: "日本語", _short: "日本語",
      nav_cockpit: "コックピット", nav_optimize: "推論最適化", nav_telemetry: "テレメトリ", nav_hardware: "ハードウェア", nav_console: "コンソール",
      theme_obsidian: "オブシディアン", theme_titanium: "チタニウム",
      hero_junction: "ジャンクション温度", hero_power: "消費電力",
      sub_edge: "エッジ", sub_mem: "VRAM", sub_vcore: "電圧", sub_load: "負荷", sub_pwm: "PWM",
      rail_sclk: "コア周波数", rail_mclk: "メモリ周波数", rail_vram: "VRAM 使用量", rail_fan: "ファン回転数",
      horizon_title: "テレメトリ波形", ribbon: "リボン", split4: "4レーン", live: "ライブ", paused: "一時停止", expand: "拡大",
      tune_title: "精密チューニング", reset_stock: "初期値に戻す",
      dial_power: "電力上限", dial_volt: "低電圧オフセット",
      btn_apply_cap: "電力適用", btn_apply_uv: "電圧適用", btn_apply: "適用", btn_commit: "確定",
      ruler_sclk: "コアクロックオフセット", ruler_mclk: "メモリ上限クロック (MCLK)",
      ppm_title: "AMD パワープロファイル",
      fan_title: "ファンカーブ", fan_auto: "自動", fan_pwm: "手動", fan_curve: "カーブ",
      fan_silent: "静音", fan_balanced: "バランス", fan_aggressive: "冷却重視", fan_drag_hint: "ノードを直接ドラッグ",
      opt_title: "推論ベンチマーク・最適化", opt_mode: "スイープモード", opt_src: "推論ワークロード",
      opt_obj: "最適化目標と下限速度", opt_floor: "最低維持速度",
      opt_power_sweep: "電力スイープ", opt_uv_bin: "低電圧探索", opt_quick_bench: "クイック計測",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "GPU シェーダー", opt_src_sim: "物理シミュ",
      opt_obj_eff: "最大 tok/s/W", opt_obj_tput: "最大 tok/s", opt_obj_cool: "低温 ≤75°C",
      opt_autofind: "↻ 自動検出", opt_probe: "接続確認",
      opt_run_quick: "▶ クイック計測を実行", opt_run_campaign: "▶ 最適化スイープ開始", opt_abort: "■ 中断して復元",
      opt_kpi_peak: "ピーク速度", opt_kpi_eff: "最高効率", opt_kpi_save: "削減電力", opt_kpi_wh: "100万 tok 電力",
      opt_pareto_title: "パレート効率フロンティア", opt_ledger_title: "実測ステップ一覧",
      opt_adopt_eyebrow: "確認後に最適設定を適用", opt_save_prof: "プロファイル保存", opt_save_apply: "保存して適用", opt_export: "JSON 出力",
      hw_title: "検出 GPU と安全トポロジー", hw_refresh: "更新",
      vram_title: "VRAM プロセスモニター", vram_meta: "/dev/dri 非使用 · /proc fdinfo リアルタイム集計",
      vram_empty: "アクティブな AMD VRAM プロセスはありません。",
      as_title: "プロセス自動切替ルール", as_meta: "LLM サーバーやアプリ起動時にプロファイルを自動適用",
      as_add: "ルール追加", as_proc_ph: "プロセス名 (例: ferrite-http, llama-server, ollama)",
      as_empty: "ルールがありません。ferrite-http や llama-server を追加できます。",
      tel_title: "4レーン同期テレメトリ", back_cockpit: "← コックピット",
      con_title: "デーモン状態 & JSON-RPC v1.0", con_stream: "ライブイベント", con_clear: "クリア", con_exec: "実行",
      save_prof_title: "チューニング保存", save_prof_btn: "保存",
      cmdk_ph: "GPU・プロファイル・言語・電力・テーマを検索…",
    },
    "ko": {
      _label: "한국어", _short: "한국어",
      nav_cockpit: "콕핏", nav_optimize: "추론 최적화", nav_telemetry: "텔레메트리", nav_hardware: "하드웨어", nav_console: "콘솔",
      theme_obsidian: "옵시디언", theme_titanium: "티타늄",
      hero_junction: "정션 온도", hero_power: "패키지 전력",
      sub_edge: "코어", sub_mem: "메모리", sub_vcore: "전압", sub_load: "사용률", sub_pwm: "팬",
      rail_sclk: "코어 클럭", rail_mclk: "메모리 클럭", rail_vram: "VRAM 점유", rail_fan: "팬 속도",
      horizon_title: "실시간 텔레메트리", ribbon: "리본", split4: "4채널", live: "실시간", paused: "일시정지", expand: "확대",
      tune_title: "정밀 튜닝", reset_stock: "기본값 복원",
      dial_power: "전력 제한", dial_volt: "언더볼트 오프셋",
      btn_apply_cap: "전력 적용", btn_apply_uv: "전압 적용", btn_apply: "적용", btn_commit: "적용",
      ruler_sclk: "코어 클럭 오프셋", ruler_mclk: "최대 메모리 클럭 (MCLK)",
      ppm_title: "AMD 전력 프로파일",
      fan_title: "팬 속도 곡선", fan_auto: "자동", fan_pwm: "수동", fan_curve: "곡선",
      fan_silent: "저소음", fan_balanced: "균형", fan_aggressive: "강력", fan_drag_hint: "점을 드래그해 조절",
      opt_title: "추론 벤치마크 및 최적화", opt_mode: "최적화 모드", opt_src: "추론 워크로드",
      opt_obj: "목표 및 최소 성능 하한", opt_floor: "최소 속도 유지",
      opt_power_sweep: "전력 스윕", opt_uv_bin: "언더볼트 탐색", opt_quick_bench: "빠른 벤치",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "GPU 셰이더", opt_src_sim: "물리 시뮬",
      opt_obj_eff: "최대 tok/s/W", opt_obj_tput: "최대 tok/s", opt_obj_cool: "저온 ≤75°C",
      opt_autofind: "↻ 자동 탐색", opt_probe: "확인",
      opt_run_quick: "▶ 실시간 빠른 벤치", opt_run_campaign: "▶ 최적화 스위프 시작", opt_abort: "■ 중단 및 복원",
      opt_kpi_peak: "최고 속도", opt_kpi_eff: "최고 효율", opt_kpi_save: "절감 전력", opt_kpi_wh: "100만 tok 전력",
      opt_pareto_title: "파레토 효율 프론티어", opt_ledger_title: "측정 스텝 기록",
      opt_adopt_eyebrow: "검토 후 최적 프로파일 적용", opt_save_prof: "프로파일 저장", opt_save_apply: "저장 및 적용", opt_export: "JSON 내보내기",
      hw_title: "감지된 GPU 및 안전 토폴로지", hw_refresh: "새로고침",
      vram_title: "실시간 VRAM 프로세스 모니터", vram_meta: "/dev/dri 미접근 · /proc fdinfo 실시간 분석",
      vram_empty: "활성 AMD VRAM 프로세스가 없습니다.",
      as_title: "프로세스 자동 전환 규칙", as_meta: "LLM 서버나 앱 실행 시 프로파일 자동 적용",
      as_add: "규칙 추가", as_proc_ph: "프로세스명 (예: ferrite-http, llama-server, ollama)",
      as_empty: "규칙이 없습니다. ferrite-http 또는 llama-server를 추가하세요.",
      tel_title: "4채널 동기화 텔레메트리", back_cockpit: "← 콕핏",
      con_title: "데몬 상태 및 JSON-RPC v1.0", con_stream: "실시간 이벤트", con_clear: "지우기", con_exec: "실행",
      save_prof_title: "튜닝 프로파일 저장", save_prof_btn: "저장",
      cmdk_ph: "GPU, 프로파일, 언어, 전력, 테마 검색…",
    },
    "es": {
      _label: "Español", _short: "ES",
      nav_cockpit: "Cabina", nav_optimize: "Optimizar", nav_telemetry: "Telemetría", nav_hardware: "Hardware", nav_console: "Consola",
      theme_obsidian: "Obsidiana", theme_titanium: "Titanio",
      hero_junction: "TEMP UNIÓN", hero_power: "POTENCIA",
      sub_edge: "BORDE", sub_mem: "MEM", sub_vcore: "VOLT", sub_load: "CARGA", sub_pwm: "PWM",
      rail_sclk: "RELOJ SCLK", rail_mclk: "MEM MCLK", rail_vram: "USO VRAM", rail_fan: "TURBINA RPM",
      horizon_title: "HORIZONTE TELEMETRÍA", ribbon: "Cinta", split4: "4 Pistas", live: "Vivo", paused: "Pausa", expand: "Ampliar",
      tune_title: "AJUSTE DE PRECISIÓN", reset_stock: "Valores de fábrica",
      dial_power: "LÍMITE POTENCIA", dial_volt: "UNDERVOLT",
      btn_apply_cap: "Aplicar W", btn_apply_uv: "Aplicar mV", btn_apply: "Aplicar", btn_commit: "Guardar",
      ruler_sclk: "OFFSET RELOJ NÚCLEO", ruler_mclk: "RELOJ MEMORIA (MCLK)",
      ppm_title: "PERFIL DE ENERGÍA AMD",
      fan_title: "CURVA DE VENTILADOR", fan_auto: "Auto", fan_pwm: "PWM", fan_curve: "Curva",
      fan_silent: "Silencio", fan_balanced: "Equilibrado", fan_aggressive: "Agresivo", fan_drag_hint: "Arrastra los puntos",
      opt_title: "OPTIMIZADOR DE INFERENCIA", opt_mode: "MODO DE BARRIDO", opt_src: "FUENTE DE CARGA",
      opt_obj: "OBJETIVO Y PISO DE VELOCIDAD", opt_floor: "Velocidad mínima",
      opt_power_sweep: "Barrido W", opt_uv_bin: "Ajuste UV", opt_quick_bench: "Bench Rápido",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "Shader GPU", opt_src_sim: "Sim Física",
      opt_obj_eff: "Máx tok/s/W", opt_obj_tput: "Máx tok/s", opt_obj_cool: "Frío ≤75°C",
      opt_autofind: "↻ Auto-Buscar", opt_probe: "Probar",
      opt_run_quick: "▶ Ejecutar Bench Rápido", opt_run_campaign: "▶ Iniciar Optimización", opt_abort: "■ Abortar y Restaurar",
      opt_kpi_peak: "PICO DECODE", opt_kpi_eff: "MEJOR EFICIENCIA", opt_kpi_save: "AHORRO W", opt_kpi_wh: "ENERGÍA / 1M TOK",
      opt_pareto_title: "FRONTERA DE EFICIENCIA PARETO", opt_ledger_title: "REGISTRO DE PASOS MEDIDOS",
      opt_adopt_eyebrow: "PROPUESTA ÓPTIMA VERIFICADA", opt_save_prof: "Guardar Perfil", opt_save_apply: "Guardar y Aplicar", opt_export: "Exportar JSON",
      hw_title: "SILICIO DETECTADO Y SEGURIDAD", hw_refresh: "Actualizar",
      vram_title: "MONITOR DE PROCESOS VRAM", vram_meta: "Cero /dev/dri · desglose /proc fdinfo en vivo",
      vram_empty: "No hay procesos activos usando VRAM AMD.",
      as_title: "REGLAS DE CAMBIO AUTOMÁTICO", as_meta: "Aplica perfiles al detectar servidores LLM o aplicaciones",
      as_add: "Añadir Regla", as_proc_ph: "Proceso (ej. ferrite-http, llama-server, ollama)",
      as_empty: "Sin reglas aún. Añade un proceso como ferrite-http o llama-server.",
      tel_title: "ESTUDIO DE TELEMETRÍA 4 PISTAS", back_cockpit: "← Cabina",
      con_title: "ESTADO DEL DAEMON Y JSON-RPC v1.0", con_stream: "FLUJO DE EVENTOS", con_clear: "Limpiar", con_exec: "Ejecutar",
      save_prof_title: "GUARDAR PERFIL", save_prof_btn: "Guardar",
      cmdk_ph: "Ir a GPU, perfil, idioma, potencia, tema o vista…",
    },
    "de": {
      _label: "Deutsch", _short: "DE",
      nav_cockpit: "Cockpit", nav_optimize: "Optimierer", nav_telemetry: "Telemetrie", nav_hardware: "Hardware", nav_console: "Konsole",
      theme_obsidian: "Obsidian", theme_titanium: "Titan",
      hero_junction: "HOTSPOT-TEMP", hero_power: "LEISTUNG",
      sub_edge: "EDGE", sub_mem: "VRAM", sub_vcore: "SPANNUNG", sub_load: "LAST", sub_pwm: "PWM",
      rail_sclk: "KERNTAKT", rail_mclk: "SPEICHERTAKT", rail_vram: "VRAM-BELEGUNG", rail_fan: "LÜFTER RPM",
      horizon_title: "TELEMETRIE-HORIZONT", ribbon: "Band", split4: "4-Spur", live: "Live", paused: "Pause", expand: "Vollbild",
      tune_title: "PRÄZISIONS-TUNING", reset_stock: "Werkseinstellung",
      dial_power: "POWER-LIMIT", dial_volt: "UNDERVOLT-OFFSET",
      btn_apply_cap: "Limit setzen", btn_apply_uv: "UV setzen", btn_apply: "Setzen", btn_commit: "Speichern",
      ruler_sclk: "KERNTAKT-OFFSET", ruler_mclk: "SPEICHERTAKT MAX (MCLK)",
      ppm_title: "AMD LEISTUNGSPROFIL",
      fan_title: "LÜFTERKURVE", fan_auto: "Auto", fan_pwm: "PWM", fan_curve: "Kurve",
      fan_silent: "Leise", fan_balanced: "Ausgewogen", fan_aggressive: "Stark", fan_drag_hint: "Punkte direkt ziehen",
      opt_title: "INFERENZ-OPTIMIERER", opt_mode: "MODUS", opt_src: "WORKLOAD-QUELLE",
      opt_obj: "ZIEL & MINDESTLEISTUNG", opt_floor: "Min. Geschwindigkeit",
      opt_power_sweep: "Watt-Sweep", opt_uv_bin: "Undervolt", opt_quick_bench: "Kurztest",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "GPU-Shader", opt_src_sim: "Physik-Sim",
      opt_obj_eff: "Max tok/s/W", opt_obj_tput: "Max tok/s", opt_obj_cool: "Kühl ≤75°C",
      opt_autofind: "↻ Auto-Suche", opt_probe: "Prüfen",
      opt_run_quick: "▶ Live-Kurztest starten", opt_run_campaign: "▶ Optimierung starten", opt_abort: "■ Abbrechen & Reset",
      opt_kpi_peak: "SPITZENRATE", opt_kpi_eff: "BESTE EFFIZIENZ", opt_kpi_save: "ERSPARNIS", opt_kpi_wh: "ENERGIE / 1M TOK",
      opt_pareto_title: "PARETO-EFFIZIENZFRONT", opt_ledger_title: "GEMESSENE SCHRITTE",
      opt_adopt_eyebrow: "OPTIMALES PROFIL ZUR PRÜFUNG", opt_save_prof: "Profil speichern", opt_save_apply: "Speichern & Aktivieren", opt_export: "JSON-Export",
      hw_title: "ERKANNTE GPUS & SICHERHEIT", hw_refresh: "Aktualisieren",
      vram_title: "LIVE-VRAM-PROZESSMONITOR", vram_meta: "Kein /dev/dri · Live /proc fdinfo Übersicht",
      vram_empty: "Keine aktiven AMD-VRAM-Prozesse erkannt.",
      as_title: "AUTO-SWITCH PROZESSREGELN", as_meta: "Profile automatisch beim Start von LLM-Servern aktivieren",
      as_add: "Regel hinzufügen", as_proc_ph: "Prozess (z.B. ferrite-http, llama-server, ollama)",
      as_empty: "Noch keine Regeln. Füge ferrite-http oder llama-server hinzu.",
      tel_title: "4-SPUR SYNCHRONE TELEMETRIE", back_cockpit: "← Cockpit",
      con_title: "DAEMON-STATUS & JSON-RPC v1.0", con_stream: "LIVE-EREIGNISSE", con_clear: "Leeren", con_exec: "Ausführen",
      save_prof_title: "PROFIL SPEICHERN", save_prof_btn: "Speichern",
      cmdk_ph: "GPU, Profil, Sprache, Limit, Theme oder Ansicht…",
    },
    "fr": {
      _label: "Français", _short: "FR",
      nav_cockpit: "Cockpit", nav_optimize: "Optimiseur", nav_telemetry: "Télémétrie", nav_hardware: "Matériel", nav_console: "Console",
      theme_obsidian: "Obsidienne", theme_titanium: "Titane",
      hero_junction: "TEMP JONCTION", hero_power: "PUISSANCE",
      sub_edge: "BORD", sub_mem: "MÉM", sub_vcore: "TENSION", sub_load: "CHARGE", sub_pwm: "PWM",
      rail_sclk: "FRÉQ SCLK", rail_mclk: "FRÉQ MCLK", rail_vram: "EMPREINTE VRAM", rail_fan: "TURBINE RPM",
      horizon_title: "HORIZON TÉLÉMÉTRIE", ribbon: "Ruban", split4: "4 Voies", live: "Direct", paused: "Pause", expand: "Agrandir",
      tune_title: "RÉGLAGE DE PRÉCISION", reset_stock: "Valeurs d'usine",
      dial_power: "PLAFOND WATTS", dial_volt: "SOUS-TENSION",
      btn_apply_cap: "Appliquer W", btn_apply_uv: "Appliquer mV", btn_apply: "Appliquer", btn_commit: "Valider",
      ruler_sclk: "OFFSET HORLOGE CŒUR", ruler_mclk: "HORLOGE MÉMOIRE (MCLK)",
      ppm_title: "PROFIL ÉNERGIE AMD",
      fan_title: "COURBE VENTILATEUR", fan_auto: "Auto", fan_pwm: "PWM", fan_curve: "Courbe",
      fan_silent: "Silence", fan_balanced: "Équilibré", fan_aggressive: "Agressif", fan_drag_hint: "Glissez les points",
      opt_title: "OPTIMISEUR D'INFÉRENCE", opt_mode: "MODE", opt_src: "SOURCE DE CHARGE",
      opt_obj: "OBJECTIF & PLANCHER DE VITESSE", opt_floor: "Vitesse minimale",
      opt_power_sweep: "Balayage W", opt_uv_bin: "Sous-tension", opt_quick_bench: "Bench Rapide",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "Shader GPU", opt_src_sim: "Sim Physique",
      opt_obj_eff: "Max tok/s/W", opt_obj_tput: "Max tok/s", opt_obj_cool: "Frais ≤75°C",
      opt_autofind: "↻ Auto-Détecter", opt_probe: "Tester",
      opt_run_quick: "▶ Lancer Bench Rapide", opt_run_campaign: "▶ Lancer Optimisation", opt_abort: "■ Arrêter et Restaurer",
      opt_kpi_peak: "DÉBIT MAX", opt_kpi_eff: "MEILLEURE EFFICACITÉ", opt_kpi_save: "ÉCONOMIE W", opt_kpi_wh: "ÉNERGIE / 1M TOK",
      opt_pareto_title: "FRONTIÈRE DE PARETO", opt_ledger_title: "JOURNAL DES MESURES",
      opt_adopt_eyebrow: "PROPOSITION OPTIMALE VÉRIFIÉE", opt_save_prof: "Enregistrer", opt_save_apply: "Enregistrer & Appliquer", opt_export: "Exporter JSON",
      hw_title: "SILICIUM DÉTECTÉ & SÉCURITÉ", hw_refresh: "Actualiser",
      vram_title: "MONITEUR DE PROCESSUS VRAM", vram_meta: "Zéro /dev/dri · analyse /proc fdinfo en direct",
      vram_empty: "Aucun processus VRAM AMD actif détecté.",
      as_title: "RÈGLES DE BASCULE AUTO", as_meta: "Applique un profil dès qu'un serveur LLM démarre",
      as_add: "Ajouter", as_proc_ph: "Processus (ex. ferrite-http, llama-server, ollama)",
      as_empty: "Aucune règle. Ajoutez ferrite-http ou llama-server.",
      tel_title: "TÉLÉMÉTRIE SYNCHRONISÉE 4 VOIES", back_cockpit: "← Cockpit",
      con_title: "ÉTAT DU DAEMON & JSON-RPC v1.0", con_stream: "FLUX D'ÉVÉNEMENTS", con_clear: "Effacer", con_exec: "Exécuter",
      save_prof_title: "ENREGISTRER LE PROFIL", save_prof_btn: "Enregistrer",
      cmdk_ph: "GPU, profil, langue, puissance, thème ou vue…",
    },
    "pt": {
      _label: "Português", _short: "PT",
      nav_cockpit: "Painel", nav_optimize: "Otimizar", nav_telemetry: "Telemetria", nav_hardware: "Hardware", nav_console: "Console",
      theme_obsidian: "Obsidiana", theme_titanium: "Titânio",
      hero_junction: "TEMP JUNÇÃO", hero_power: "POTÊNCIA",
      sub_edge: "BORDA", sub_mem: "MEM", sub_vcore: "TENSÃO", sub_load: "USO", sub_pwm: "PWM",
      rail_sclk: "CLOCK SCLK", rail_mclk: "MEM MCLK", rail_vram: "USO VRAM", rail_fan: "VENTOINHA RPM",
      horizon_title: "HORIZONTE TELEMETRIA", ribbon: "Fita", split4: "4 Faixas", live: "Vivo", paused: "Pausa", expand: "Expandir",
      tune_title: "AJUSTE DE PRECISÃO", reset_stock: "Padrão de fábrica",
      dial_power: "LIMITE POTÊNCIA", dial_volt: "UNDERVOLT",
      btn_apply_cap: "Aplicar W", btn_apply_uv: "Aplicar mV", btn_apply: "Aplicar", btn_commit: "Salvar",
      ruler_sclk: "OFFSET CLOCK NÚCLEO", ruler_mclk: "CLOCK MEMÓRIA (MCLK)",
      ppm_title: "PERFIL DE ENERGIA AMD",
      fan_title: "CURVA DA VENTOINHA", fan_auto: "Auto", fan_pwm: "PWM", fan_curve: "Curva",
      fan_silent: "Silencioso", fan_balanced: "Equilibrado", fan_aggressive: "Agressivo", fan_drag_hint: "Arraste os pontos",
      opt_title: "OTIMIZADOR DE INFERÊNCIA", opt_mode: "MODO DE VARREDURA", opt_src: "FONTE DE CARGA",
      opt_obj: "OBJETIVO E PISO DE VELOCIDADE", opt_floor: "Velocidade mínima",
      opt_power_sweep: "Varredura W", opt_uv_bin: "Undervolt", opt_quick_bench: "Bench Rápido",
      opt_src_openai: "OpenAI / llama.cpp", opt_src_shader: "Shader GPU", opt_src_sim: "Sim Física",
      opt_obj_eff: "Máx tok/s/W", opt_obj_tput: "Máx tok/s", opt_obj_cool: "Frio ≤75°C",
      opt_autofind: "↻ Auto-Buscar", opt_probe: "Testar",
      opt_run_quick: "▶ Executar Bench Rápido", opt_run_campaign: "▶ Iniciar Otimização", opt_abort: "■ Abortar e Restaurar",
      opt_kpi_peak: "PICO DECODE", opt_kpi_eff: "MELHOR EFICIÊNCIA", opt_kpi_save: "ECONOMIA W", opt_kpi_wh: "ENERGIA / 1M TOK",
      opt_pareto_title: "FRONTEIRA DE PARETO", opt_ledger_title: "REGISTRO DE ETAPAS",
      opt_adopt_eyebrow: "PROPOSTA ÓTIMA VERIFICADA", opt_save_prof: "Salvar Perfil", opt_save_apply: "Salvar e Aplicar", opt_export: "Exportar JSON",
      hw_title: "SILÍCIO DETECTADO E SEGURANÇA", hw_refresh: "Atualizar",
      vram_title: "MONITOR DE PROCESSOS VRAM", vram_meta: "Zero /dev/dri · leitura /proc fdinfo ao vivo",
      vram_empty: "Nenhum processo usando VRAM AMD no momento.",
      as_title: "REGRAS DE TROCA AUTOMÁTICA", as_meta: "Aplica perfil automaticamente ao iniciar servidores LLM",
      as_add: "Adicionar", as_proc_ph: "Processo (ex. ferrite-http, llama-server, ollama)",
      as_empty: "Sem regras ainda. Adicione ferrite-http ou llama-server.",
      tel_title: "TELEMETRIA SINCRONIZADA 4 FAIXAS", back_cockpit: "← Painel",
      con_title: "STATUS DO DAEMON E JSON-RPC v1.0", con_stream: "EVENTOS AO VIVO", con_clear: "Limpar", con_exec: "Executar",
      save_prof_title: "SALVAR PERFIL", save_prof_btn: "Salvar",
      cmdk_ph: "Ir para GPU, perfil, idioma, potência, tema ou tela…",
    },
  };

  const packs = { ...BUILTIN };
  let activeLang = "en";

  function normalizeCode(raw) {
    if (!raw) return "en";
    const s = String(raw).trim();
    if (packs[s]) return s;
    const low = s.toLowerCase();
    if (low.startsWith("zh")) return "zh-CN";
    const base = low.split("-")[0];
    for (const k of Object.keys(packs)) {
      if (k.toLowerCase() === low || k.toLowerCase().split("-")[0] === base) return k;
    }
    return "en";
  }

  function detectLocale() {
    const saved = localStorage.getItem("infertune_lang");
    if (saved && packs[saved]) return saved;
    return normalizeCode(navigator.language || "en");
  }

  function t(key, vars) {
    let txt = packs[activeLang]?.[key] ?? packs.en[key] ?? key;
    if (vars) {
      for (const [k, v] of Object.entries(vars)) {
        txt = txt.replaceAll(`{${k}}`, String(v));
      }
    }
    return txt;
  }

  function applyDom() {
    document.documentElement.lang = activeLang;
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const k = el.getAttribute("data-i18n");
      if (k) el.textContent = t(k);
    });
    document.querySelectorAll("[data-i18n-ph]").forEach((el) => {
      const k = el.getAttribute("data-i18n-ph");
      if (k) el.setAttribute("placeholder", t(k));
    });
  }

  function setLang(code) {
    activeLang = packs[code] ? code : normalizeCode(code);
    localStorage.setItem("infertune_lang", activeLang);
    applyDom();
    return activeLang;
  }

  function listLocales() {
    return Object.entries(packs).map(([code, obj]) => ({
      code,
      label: obj._label || code,
      short: obj._short || code.toUpperCase().slice(0, 4),
      custom: !BUILTIN[code],
    }));
  }

  function registerPack(code, dict) {
    if (!code || !dict || typeof dict !== "object") return;
    packs[code] = { ...packs.en, ...dict, _label: dict._label || code, _short: dict._short || code.toUpperCase().slice(0, 4) };
  }

  activeLang = detectLocale();
  window.InferTuneI18n = { t, setLang, getLang: () => activeLang, applyDom, listLocales, registerPack, normalizeCode };
})();
