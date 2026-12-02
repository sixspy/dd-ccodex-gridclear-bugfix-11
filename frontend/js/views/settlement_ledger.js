export const settlementLedgerView = `
<section class="view settlement-ledger" v-if="tab===2">
  <header class="view-head"><h2>结算流水</h2><p class="muted">双审两票齐备后方可升正正式结算草案</p></header>
  <div class="toolbar">
    <select v-model.number="selectedPeriod"><option v-for="p in periods" :key="p.id" :value="p.id">{{p.period_code}}</option></select>
    <button class="btn accent" v-if="canDispatch" @click="doPostFormal">正式结算回写</button>
    <button class="btn" v-if="canTrade" @click="doApprove">双审投票</button>
    <button class="btn" v-if="canDispatch" :disabled="!canPromote" @click="doPromote">草案升正</button>
    <span class="muted" v-if="canDispatch && !canPromote">缺第二票，升正禁用</span>
  </div>
  <div class="approval-strip">
    <strong>双审票数 {{ currentApproval.approved_count }}/2</strong>
    <span :class="currentApproval.dual_approved ? 'pill formal' : 'pill draft'">
      {{ currentApproval.dual_approved ? '已双审' : (currentApproval.approved_count > 0 ? '单票待审' : '未开审') }}
    </span>
    <span class="muted">角色：{{ currentApproval.roles.length ? currentApproval.roles.join(' · ') : '—' }}</span>
    <span class="muted" v-if="!currentApproval.dual_approved">缺票时升正按钮禁用，正式结算不动</span>
  </div>
  <div class="ledger-summary">
    <span>正式条数 {{ formalCount }}</span>
    <span>草案条数 {{ draftCount }}</span>
    <span>累计电量 {{ totalEnergy }} MWh</span>
  </div>
  <table class="data-table stripe">
    <thead><tr><th>时段</th><th>机组</th><th>电量</th><th>电价</th><th>金额</th><th>性质</th><th>双审</th></tr></thead>
    <tbody>
      <tr v-for="row in filteredLedger" :key="row.id" :class="row.entry_kind">
        <td>{{ row.period_code }}</td><td>{{ row.unit_code }}</td>
        <td class="num">{{ row.energy_mwh }}</td><td class="num">{{ row.price_yuan_mwh }}</td>
        <td class="num">{{ row.amount_yuan }}</td><td><span class="pill">{{ row.entry_kind }}</span></td>
        <td><span class="pill" :class="row.approval && row.approval.dual_approved ? 'formal' : 'draft'">{{ row.approval ? row.approval.approved_count + '/2' : '0/2' }}</span></td>
      </tr>
    </tbody>
  </table>
  <h3>影子待审匣</h3>
  <p class="hint" v-if="!pendingReview.length">暂无待审草案</p>
  <ul class="review-box" v-else>
    <li v-for="b in pendingReview" :key="b.entry_id">
      <code>{{ b.period_code }}</code>
      <span>{{ b.unit_code }}</span>
      <span class="num">{{ b.energy_mwh }} MWh</span>
      <span class="pill" :class="b.approval.dual_approved ? 'formal' : 'draft'">票 {{ b.approval.approved_count }}/2</span>
      <span class="muted">{{ b.approval.dual_approved ? '票齐待迁入' : '正式结算未动' }}</span>
    </li>
  </ul>
</section>`;
