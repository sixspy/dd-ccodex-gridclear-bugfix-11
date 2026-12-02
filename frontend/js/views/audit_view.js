export const auditView = `
<section class="view audit" v-if="tab===9">
  <header class="view-head"><h2>操作审计</h2><p class="muted">关闸、出清、封存、双审投票与缺票拒升正留痕</p></header>
  <ul class="audit-feed">
    <li v-for="a in auditRows" :key="a.id">
      <time>{{ a.created_at }}</time>
      <strong>{{ a.actor }}</strong>
      <span :class="a.action === '双审缺票拒升正' ? 'err' : ''">{{ a.action }}</span>
      <code>{{ a.target }}</code>
    </li>
  </ul>
  <p class="hint">「双审缺票拒升正」与「草案升正」成对出现；缺票时不得只有升正而无拒升正留痕。</p>
</section>`;