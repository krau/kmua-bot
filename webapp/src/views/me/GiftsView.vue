<script setup lang="ts">
/**
 * Greenhouse v2: Garden shop, basket, 3-to-1 & hybrid crafting, herbarium, and active buffs.
 */
import { computed, onUnmounted, ref, watch } from "vue";

import {
  buyGift,
  craftHybridGift,
  craftUpgradeGift,
  fetchGiftCatalog,
  fetchGiftOverview,
  fetchMyGifts,
  sendGift,
} from "@/api/endpoints/me";
import { isApiError } from "@/api/errors";
import type { Gift, GiftCraftHybridOption, GiftCraftUpgradeOption } from "@/api/types";
import PageHeader from "@/components/PageHeader.vue";
import SettingsRow from "@/components/SettingsRow.vue";
import SettingsSection from "@/components/SettingsSection.vue";
import StateBlock from "@/components/StateBlock.vue";
import { useAsyncData } from "@/composables/useAsyncData";
import { useNotice } from "@/composables/useNotice";
import { t } from "@/i18n";
import { useMeStore } from "@/stores/me";
import { confirm, haptics } from "@/telegram";
import { formatDate } from "@/utils/format";

type TabKey = "shop" | "bag" | "craft" | "book" | "history";

const activeTab = ref<TabKey>("shop");
const bag = useAsyncData((signal) => fetchMyGifts(false, signal));
const given = useAsyncData((signal) => fetchMyGifts(true, signal));
const catalog = useAsyncData((signal) => fetchGiftCatalog(signal));
const overview = useAsyncData((signal) => fetchGiftOverview(signal));
const meStore = useMeStore();
const { notify, notifyError } = useNotice();

const busyId = ref<string | number | null>(null);
const lastEffect = ref<string | null>(null);
const overviewFetchedAt = ref<number>(Date.now());
const nowMs = ref<number>(Date.now());

watch(
  () => overview.data.value,
  () => {
    overviewFetchedAt.value = Date.now();
    nowMs.value = overviewFetchedAt.value;
  },
);

const countdownTimer = window.setInterval(() => {
  nowMs.value = Date.now();
}, 15_000);
onUnmounted(() => {
  window.clearInterval(countdownTimer);
});

const bagItems = computed(() => bag.data.value ?? []);
const givenItems = computed(() => given.data.value ?? []);
const ov = computed(() => overview.data.value);

const liveBuffs = computed(() => {
  if (!ov.value) return [];
  const elapsedSec = Math.max(0, Math.floor((nowMs.value - overviewFetchedAt.value) / 1000));
  return ov.value.active_buffs
    .map((b) => ({
      ...b,
      remaining_seconds: b.remaining_seconds - elapsedSec,
    }))
    .filter((b) => b.remaining_seconds > 0);
});

const craftReadyCount = computed(() => {
  if (!ov.value) return 0;
  const ups = ov.value.upgrade_options.length;
  const hybs = ov.value.hybrid_options.filter((h) => h.craftable).length;
  return ups + hybs;
});

const loading = computed(
  () =>
    (bag.loading.value && !bag.data.value) ||
    (given.loading.value && !given.data.value) ||
    (overview.loading.value && !overview.data.value) ||
    (catalog.loading.value && !catalog.data.value),
);
const error = computed(
  () => bag.error.value ?? overview.error.value ?? catalog.error.value ?? given.error.value,
);

const tabs = computed(() => [
  { key: "shop" as TabKey, label: t("gifts.tabShop"), badge: "" },
  {
    key: "bag" as TabKey,
    label: t("gifts.tabBag"),
    badge: bagItems.value.length ? String(bagItems.value.length) : "",
  },
  {
    key: "craft" as TabKey,
    label: t("gifts.tabCraft"),
    badge: craftReadyCount.value ? String(craftReadyCount.value) : "",
  },
  { key: "book" as TabKey, label: t("gifts.tabBook"), badge: "" },
  { key: "history" as TabKey, label: t("gifts.tabHistory"), badge: "" },
]);

function sourceLabel(gift: Gift): string {
  if (gift.source === "craft") return ` · ${t("gifts.sourceCraft")}`;
  if (gift.source === "hybrid") return ` · ${t("gifts.sourceHybrid")}`;
  if (gift.source === "transfer") return ` · ${t("gifts.sourceTransfer")}`;
  if (gift.source === "waifu") return ` · ${t("gifts.sourceWaifu")}`;
  if (gift.source === "bottle") return ` · ${t("gifts.sourceBottle")}`;
  if (gift.source === "bot_gift") return ` · ${t("gifts.sourceBotGift")}`;
  return "";
}

async function refreshAll(): Promise<void> {
  await Promise.allSettled([
    bag.reload(),
    given.reload(),
    catalog.reload(),
    overview.reload(),
    meStore.load(true),
  ]);
}

async function buy(giftId: string, name: string, price: number): Promise<void> {
  if (
    !(await confirm({
      title: t("gifts.buy"),
      message: t("gifts.buyConfirm", { name, price }),
      confirmText: t("gifts.buy"),
    }))
  )
    return;
  busyId.value = giftId;
  try {
    const item = await buyGift(giftId);
    await refreshAll();
    notify(
      t("gifts.bought", {
        rarity: `${item.rarity_emoji}${item.rarity_name}`,
        name: `${item.emoji}${item.display_name}`,
      }),
    );
    haptics.success();
  } catch (err) {
    notifyError(isApiError(err) ? t(`errors.${err.code}`) : t("app.loadFailed"));
    haptics.error();
  } finally {
    busyId.value = null;
  }
}

async function send(id: number, name: string): Promise<void> {
  if (
    !(await confirm({
      title: t("gifts.send"),
      message: t("gifts.sendConfirm", { name }),
      confirmText: t("gifts.send"),
      destructive: true,
    }))
  )
    return;
  busyId.value = id;
  try {
    const result = await sendGift(id);
    await refreshAll();
    lastEffect.value = result.detail;
    notify(
      t("gifts.sent", {
        rarity: `${result.gift.rarity_emoji}${result.gift.rarity_name}`,
        name: `${result.gift.emoji}${result.gift.display_name}`,
      }),
    );
    haptics.success();
  } catch (err) {
    notifyError(isApiError(err) ? t(`errors.${err.code}`) : t("app.loadFailed"));
    haptics.error();
  } finally {
    busyId.value = null;
  }
}

async function doUpgrade(opt: GiftCraftUpgradeOption): Promise<void> {
  if (
    !(await confirm({
      title: t("gifts.craftUpgrade"),
      message: t("gifts.craftUpgradeConfirm", {
        from: opt.from_rarity_name,
        to: opt.to_rarity_name,
        name: opt.display_name,
      }),
      confirmText: t("gifts.tabCraft"),
    }))
  )
    return;
  const key = `up:${opt.gift_id}:${opt.from_rarity}`;
  busyId.value = key;
  try {
    const minted = await craftUpgradeGift(opt.gift_id, opt.from_rarity);
    await refreshAll();
    notify(
      t("gifts.crafted", {
        rarity: `${minted.rarity_emoji}${minted.rarity_name}`,
        name: `${minted.emoji}${minted.display_name}`,
      }),
    );
    haptics.success();
  } catch (err) {
    notifyError(isApiError(err) ? t(`errors.${err.code}`) : t("app.loadFailed"));
    haptics.error();
  } finally {
    busyId.value = null;
  }
}

async function doHybrid(opt: GiftCraftHybridOption): Promise<void> {
  if (!opt.craftable) return;
  if (
    !(await confirm({
      title: t("gifts.craftHybrid"),
      message: t("gifts.craftHybridConfirm", {
        recipe: opt.name,
        result: opt.result_display_name,
      }),
      confirmText: t("gifts.tabCraft"),
    }))
  )
    return;
  const key = `hyb:${opt.recipe_id}`;
  busyId.value = key;
  try {
    const minted = await craftHybridGift(opt.recipe_id);
    await refreshAll();
    notify(
      t("gifts.crafted", {
        rarity: `${minted.rarity_emoji}${minted.rarity_name}`,
        name: `${minted.emoji}${minted.display_name}`,
      }),
    );
    haptics.success();
  } catch (err) {
    notifyError(isApiError(err) ? t(`errors.${err.code}`) : t("app.loadFailed"));
    haptics.error();
  } finally {
    busyId.value = null;
  }
}

function reload(): void {
  void bag.reload();
  void given.reload();
  void catalog.reload();
  void overview.reload();
}
</script>

<template>
  <PageHeader :title="t('gifts.title')" />

  <StateBlock :loading="loading" :loading-label="t('gifts.shop')" :error="error" @retry="reload">
    <div
      v-if="ov"
      class="mb-related grid grid-cols-3 gap-2 rounded-container bg-surface px-related py-related text-center"
    >
      <div>
        <div class="text-note text-hint">{{ t("gifts.coins") }}</div>
        <div class="font-semibold text-ink">{{ ov.coins }}</div>
      </div>
      <div>
        <div class="text-note text-hint">{{ t("gifts.collection") }}</div>
        <div class="font-semibold text-ink">{{ ov.unlocked_count }}/{{ ov.total_species }}</div>
      </div>
      <div>
        <div class="text-note text-hint">{{ t("gifts.pity") }}</div>
        <div class="font-semibold text-ink">{{ ov.pity_count }}/{{ ov.pity_hard_cap }}</div>
      </div>
    </div>

    <div role="tablist" class="mb-related flex gap-1.5 overflow-x-auto pb-1">
      <button
        v-for="tab in tabs"
        :key="tab.key"
        type="button"
        role="tab"
        :aria-selected="activeTab === tab.key"
        class="shrink-0 rounded-full px-3 py-1.5 text-sub font-medium transition-colors"
        :class="activeTab === tab.key ? 'bg-accent text-white' : 'bg-surface text-hint'"
        @click="activeTab = tab.key"
      >
        {{ tab.label }}
        <span v-if="tab.badge" class="ml-1 opacity-80">{{ tab.badge }}</span>
      </button>
    </div>

    <SettingsSection v-if="lastEffect" :label="t('gifts.lastEffect')">
      <p class="bg-surface rounded-container whitespace-pre-wrap px-related py-related text-sub">
        {{ lastEffect }}
      </p>
    </SettingsSection>

    <SettingsSection v-if="liveBuffs.length" :label="t('gifts.activeBuffs')">
      <SettingsRow
        v-for="buff in liveBuffs"
        :key="buff.key"
        :label="buff.name"
        :hint="buff.summary"
        :value="
          t('gifts.remainingMin', {
            min: Math.max(1, Math.floor(buff.remaining_seconds / 60)),
          })
        "
      />
    </SettingsSection>

    <template v-if="activeTab === 'shop'">
      <SettingsSection
        :label="t('gifts.shop')"
        :hint="
          ov?.discount_label ? `${ov.discount_label} · ${t('gifts.shopHint')}` : t('gifts.shopHint')
        "
      >
        <SettingsRow
          v-for="item in catalog.data.value ?? []"
          :key="item.gift_id"
          :label="`${item.emoji} ${item.display_name}`"
          :hint="
            `${item.description}\n${t('gifts.effect', { comment: item.comment })}` +
            (item.effect_scaling ? `\n${item.effect_scaling}` : '')
          "
          :value="
            item.original_price && item.original_price > item.price
              ? `${item.price} (${item.original_price})`
              : item.price
          "
          :busy="busyId === item.gift_id"
          navigable
          @click="buy(item.gift_id, item.display_name, item.price)"
        />
      </SettingsSection>
    </template>

    <template v-else-if="activeTab === 'bag'">
      <SettingsSection v-if="bagItems.length" :label="t('gifts.inBag')">
        <SettingsRow
          v-for="gift in bagItems"
          :key="gift.id"
          :label="`${gift.emoji} ${gift.display_name}`"
          :hint="`${formatDate(gift.created_at)}${sourceLabel(gift)}`"
          :value="`${gift.rarity_emoji} ${gift.rarity_name}`"
          :busy="busyId === gift.id"
          navigable
          @click="send(gift.id, gift.display_name)"
        />
      </SettingsSection>
      <SettingsSection v-else :label="t('gifts.inBag')">
        <SettingsRow :label="t('gifts.noInventory')" />
      </SettingsSection>
    </template>

    <template v-else-if="activeTab === 'craft'">
      <SettingsSection :label="t('gifts.craftUpgrade')" :hint="t('gifts.craftUpgradeHint')">
        <template v-if="ov && ov.upgrade_options.length">
          <SettingsRow
            v-for="opt in ov.upgrade_options"
            :key="`${opt.gift_id}:${opt.from_rarity}`"
            :label="`${opt.emoji} ${opt.display_name}`"
            :hint="`${opt.from_rarity_name} × ${opt.required_count} → ${opt.to_rarity_name}`"
            :value="`×${opt.owned_count}`"
            :busy="busyId === `up:${opt.gift_id}:${opt.from_rarity}`"
            navigable
            @click="doUpgrade(opt)"
          />
        </template>
        <SettingsRow v-else :label="t('gifts.craftUpgradeEmpty')" />
      </SettingsSection>

      <SettingsSection v-if="ov" :label="t('gifts.craftHybrid')" :hint="t('gifts.craftHybridHint')">
        <SettingsRow
          v-for="opt in ov.hybrid_options"
          :key="opt.recipe_id"
          :label="`${opt.result_emoji} ${opt.name} → ${opt.result_display_name}`"
          :hint="`${opt.description}\n${opt.ingredient_a_name} (${opt.min_rarity_name}+) + ${opt.ingredient_b_name} (${opt.min_rarity_name}+)`"
          :value="opt.craftable ? t('gifts.ready') : t('gifts.missingMaterials')"
          :busy="busyId === `hyb:${opt.recipe_id}`"
          :navigable="opt.craftable"
          @click="doHybrid(opt)"
        />
      </SettingsSection>
    </template>

    <template v-else-if="activeTab === 'book'">
      <SettingsSection v-if="ov" :label="t('gifts.herbarium')" :hint="t('gifts.herbariumHint')">
        <SettingsRow
          v-for="entry in ov.herbarium"
          :key="entry.gift_id"
          :label="
            entry.unlocked
              ? `${entry.emoji} ${entry.display_name}`
              : `❔ ${t('gifts.lockedSpecies')}`
          "
          :hint="
            entry.unlocked
              ? `${entry.description}\n${t('gifts.statsLine', { bag: entry.in_bag, sent: entry.sent_count })}`
              : entry.purchasable
                ? `${entry.price} ${t('gifts.coins')}`
                : t('gifts.hiddenObtain')
          "
          :value="entry.unlocked ? t('gifts.maxRarity', { rarity: entry.max_rarity_name }) : '—'"
        />
      </SettingsSection>
    </template>

    <template v-else>
      <SettingsSection v-if="givenItems.length" :label="t('gifts.sentToBot')">
        <SettingsRow
          v-for="gift in givenItems"
          :key="gift.id"
          :label="`${gift.emoji} ${gift.display_name}`"
          :hint="formatDate(gift.sent_at ?? gift.created_at)"
          :value="`${gift.rarity_emoji} ${gift.rarity_name}`"
        />
      </SettingsSection>
      <SettingsSection v-else :label="t('gifts.sentToBot')">
        <SettingsRow :label="t('gifts.noHistory')" />
      </SettingsSection>
    </template>
  </StateBlock>
</template>
