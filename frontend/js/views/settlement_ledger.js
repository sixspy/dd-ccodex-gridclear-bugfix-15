export const settlementLedgerView = `
<section class="view settlement-ledger" v-if="tab===2">
  <header class="view-head"><h2>结算流水</h2><p class="muted">草案、升正、日终批次与正式入账</p></header>

  <div class="eod-panel" data-testid="eod-batch-panel">
    <div class="toolbar">
      <button class="btn accent" v-if="canDispatch" data-testid="eod-run-btn" @click="doRunEod">执行日终结算批</button>
      <span class="pill" :class="auditSwitch && auditSwitch.enabled ? 'formal' : 'locked'"
            data-testid="ledger-switch-pill">
        审计总闸：{{ auditSwitch ? (auditSwitch.enabled ? '开启' : '关闭') : '加载中' }}
      </span>
      <span class="muted">开关关闭时日终批同事务拒写，批次列表必须为空</span>
    </div>
    <table class="data-table compact" data-testid="eod-batch-table">
      <thead><tr>
        <th>批次号</th><th>交易日</th><th>范围</th><th>状态</th><th>开关</th>
        <th class="num">落账行</th><th class="num">跳过行</th><th class="num">电量MWh</th>
        <th class="num">金额元</th><th>执行人</th><th>时间</th>
      </tr></thead>
      <tbody>
        <tr v-for="b in eodBatches" :key="b.id">
          <td><code>{{ b.batch_no }}</code></td>
          <td>{{ b.trade_date }}</td>
          <td>{{ b.scope === 'period' ? '单时段' : '整日' }}</td>
          <td><span class="pill formal">{{ b.status }}</span></td>
          <td><span class="pill" :class="b.switch_enabled ? 'formal' : 'locked'">{{ b.switch_enabled ? '开启' : '关闭' }}</span></td>
          <td class="num">{{ b.inserted_rows }}</td>
          <td class="num">{{ b.skipped_rows }}</td>
          <td class="num">{{ Number(b.total_energy_mwh).toFixed(2) }}</td>
          <td class="num">{{ Number(b.total_amount_yuan).toFixed(2) }}</td>
          <td>{{ b.created_by }}</td>
          <td>{{ b.created_at }}</td>
        </tr>
        <tr v-if="!eodBatches.length"><td colspan="11" class="muted">暂无日终批次（审计总开关关闭时关闸拒写，列表为空）</td></tr>
      </tbody>
    </table>
  </div>

  <div class="toolbar ledger-toolbar">
    <select v-model.number="selectedPeriod"><option v-for="p in periods" :key="p.id" :value="p.id">{{p.trade_date}} {{p.period_code}}</option></select>
    <button class="btn accent" v-if="canDispatch" @click="doPostFormal">正式结算回写</button>
    <button class="btn" v-if="canDispatch" @click="doPromote">草案升正</button>
  </div>
  <div class="ledger-summary">
    <span>正式条数 {{ formalCount }}</span>
    <span class="pill" :class="auditSwitch && auditSwitch.enabled ? 'formal' : 'locked'">
      审计总闸{{ auditSwitch && !auditSwitch.enabled ? '关闭（禁落账）' : '开启' }}
    </span>
    <span>草案条数 {{ draftCount }}</span>
    <span>累计电量 {{ totalEnergy }} MWh</span>
  </div>
  <table class="data-table stripe">
    <thead><tr><th>时段</th><th>机组</th><th>电量</th><th>电价</th><th>金额</th><th>性质</th></tr></thead>
    <tbody>
      <tr v-for="row in filteredLedger" :key="row.id" :class="row.entry_kind">
        <td>{{ row.period_code }}</td><td>{{ row.unit_code }}</td>
        <td class="num">{{ row.energy_mwh }}</td><td class="num">{{ row.price_yuan_mwh }}</td>
        <td class="num">{{ row.amount_yuan }}</td><td><span class="pill" :class="row.entry_kind">{{ row.entry_kind }}</span></td>
      </tr>
    </tbody>
  </table>
</section>`;
