export const auditView = `
<section class="view audit" v-if="tab===9">
  <header class="view-head">
    <h2>操作审计</h2>
    <p class="muted">审计总闸、关闸、出清、封存、日终批次与结算留痕</p>
  </header>

  <div class="audit-switch-panel" data-testid="audit-switch-panel"
       :class="auditSwitch && !auditSwitch.enabled ? 'is-off' : 'is-on'">
    <div class="switch-main">
      <div class="switch-title">
        <span class="switch-name">审计总开关</span>
        <span class="switch-gate-key">卡位键：{{ auditSwitch ? auditSwitch.gate_key : '开关落账卡位' }}</span>
      </div>
      <span class="switch-pill" data-testid="audit-switch-state"
            :class="auditSwitch && auditSwitch.enabled ? 'on' : 'off'">
        {{ auditSwitch ? (auditSwitch.enabled ? '开启' : '关闭') : '加载中' }}
      </span>
      <span class="switch-meta muted" v-if="auditSwitch">
        最近变更：{{ auditSwitch.updated_by || 'system' }} · {{ auditSwitch.updated_at || '—' }}
        <template v-if="auditSwitch.remark"> · {{ auditSwitch.remark }}</template>
      </span>
    </div>
    <div class="switch-actions">
      <button class="btn warn" v-if="canDispatch && auditSwitch && auditSwitch.enabled"
              data-testid="audit-switch-off-btn" @click="toggleAuditSwitch(false)">
        关闭总闸（禁日终落账）
      </button>
      <button class="btn accent" v-if="canDispatch && auditSwitch && !auditSwitch.enabled"
              data-testid="audit-switch-on-btn" @click="toggleAuditSwitch(true)">
        开启总闸（恢复日终落账）
      </button>
      <span class="muted switch-hint">
        关闭后，日终批次与正式结算写口在同一事务内被拒：正式日终账无新行、日终批次列表为空。
      </span>
    </div>
  </div>

  <h3 class="feed-title">审计留痕</h3>
  <ul class="audit-feed" data-testid="audit-feed">
    <li v-for="a in auditRows" :key="a.id">
      <time>{{ a.created_at }}</time>
      <strong>{{ a.actor }}</strong>
      <span class="audit-action">{{ a.action }}</span>
      <code>{{ a.target }}</code>
    </li>
  </ul>
</section>`;
