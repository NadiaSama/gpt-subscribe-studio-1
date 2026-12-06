import { Group, Radio, Select, Stack } from "@mantine/core";

import type { Plan } from "../api/client";
import { FAMILIES, PRO_TIERS, REGIONS, familyOf, isProFamily } from "../plans";

interface Props {
  plan: Plan;
  onPlan: (plan: Plan) => void;
  country: string;
  onCountry: (country: string) => void;
  disabled?: boolean;
}

export function PlanPicker({ plan, onPlan, country, onCountry, disabled }: Props) {
  const family = familyOf(plan);
  return (
    <Stack gap="md">
      <Radio.Group
        label="套餐"
        value={family}
        onChange={(value) => {
          if (value === "plus" || value === "go" || value === "team") {
            onPlan(value);
          } else if (value === "pro") {
            onPlan(isProFamily(plan) ? plan : "pro_lite");
          }
        }}
      >
        <Group mt="xs">
          {FAMILIES.map(({ id, label }) => (
            <Radio key={id} value={id} label={label} disabled={disabled} />
          ))}
        </Group>
      </Radio.Group>

      {family === "pro" && (
        <Radio.Group
          label="Pro 档位"
          value={plan}
          onChange={(value) => {
            if (value === "pro_lite" || value === "pro" || value === "pro_max") {
              onPlan(value);
            }
          }}
        >
          <Group mt="xs">
            {PRO_TIERS.map(({ id, label }) => (
              <Radio key={id} value={id} label={label} disabled={disabled} />
            ))}
          </Group>
        </Radio.Group>
      )}

      <Select
        label={plan === "team" ? "账单国家/地区" : "地区"}
        description={plan !== "team" ? "用于创建结账并对齐出口代理。" : undefined}
        placeholder="请选择"
        searchable
        withAsterisk
        data={REGIONS.map((item) => ({ value: item.code, label: `${item.label} (${item.code})` }))}
        value={country || null}
        onChange={(value) => onCountry(value ?? "")}
        disabled={disabled}
      />
    </Stack>
  );
}
