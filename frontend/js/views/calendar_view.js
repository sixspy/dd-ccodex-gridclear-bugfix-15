export const calendarView = `
<section class="view calendar" v-if="tab===5">
  <header class="view-head"><h2>交易日历</h2><p class="muted">竞价日、申报截止与日终批次状态</p></header>

  <div class="calendar-switch-banner" data-testid="calendar-switch-banner"
       :class="auditSwitch && !auditSwitch.enabled ? 'is-off' : 'is-on'">
    <span>审计总开关（日终总闸）：
      <strong data-testid="calendar-switch-state">{{ auditSwitch ? (auditSwitch.enabled ? '开启' : '关闭') : '加载中' }}</strong>
    </span>
    <span class="muted">关闭时日终批次不落库，日终批次列表为空</span>
  </div>

  <motion-card v-for="d in marketDays" :key="d.id" class="day-card" :label="d.trade_date" :value="d.market_status"/>

  <h3>日终批次</h3>
  <table class="data-table compact" data-testid="calendar-eod-table">
    <thead><tr><th>交易日</th><th>批次号</th><th>状态</th><th>开关</th><th class="num">落账行</th><th>时间</th></tr></thead>
    <tbody>
      <tr v-for="b in eodBatches" :key="b.id">
        <td>{{ b.trade_date }}</td>
        <td><code>{{ b.batch_no }}</code></td>
        <td><span class="pill formal">{{ b.status }}</span></td>
        <td><span class="pill" :class="b.switch_enabled ? 'formal' : 'locked'">{{ b.switch_enabled ? '开启' : '关闭' }}</span></td>
        <td class="num">{{ b.inserted_rows }}</td>
        <td>{{ b.created_at }}</td>
      </tr>
      <tr v-if="!eodBatches.length"><td colspan="6" class="muted">该交易日历视图暂无日终批次记录</td></tr>
    </tbody>
  </table>

  <h3>交割时段</h3>
  <div class="period-timeline">
    <div v-for="p in periods" :key="p.id" class="period-chip">
      <strong>{{ p.period_code }}</strong>
      <span>{{ p.hour_start }}–{{ p.hour_end }}</span>
      <span class="demand">{{ p.demand_mwh }} MWh</span>
      <span class="gate" :class="p.gate_state">{{ p.gate_state }}</span>
    </div>
  </div>
</section>`;
