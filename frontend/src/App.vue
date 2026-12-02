<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">合同风险条款审查台</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">法务、业务人员和签约方在审查台中对合同条款进行文本比对、风险提示和条款修正，系统基于本地规则匹配识别常见条款陷阱并提供替换建议。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "合同登记", path: "/contract" }, { label: "合同正文", path: "/contract_text" }, { label: "条款扫描", path: "/clause_scanner" }, { label: "风险记录", path: "/risk_entry" }, { label: "修正建议", path: "/replacement" }, { label: "修订核认回执", path: "/revision_receipt" }, { label: "审查规则", path: "/rule_set" }, { label: "模板管理", path: "/template" }, { label: "版本比对", path: "/compare" }, { label: "审批流程", path: "/approval" }, { label: "签章管理", path: "/stamp" }, { label: "签约方信息", path: "/party_info" }, { label: "归档记录", path: "/archive" }, { label: "到期提醒", path: "/expiry" }, { label: "条款冲突", path: "/conflict" }, { label: "补充协议", path: "/amendment" }, { label: "争议案件", path: "/dispute" }, { label: "风险统计", path: "/statistics" }, { label: "外聘意见", path: "/external_opinion" }, { label: "案例库", path: "/knowledge" }]
</script>
