import { ActionIcon, Badge, Code, CopyButton, Group, Table, Text, Tooltip } from "@mantine/core";
import { IconCheck, IconCopy, IconExternalLink } from "@tabler/icons-react";

import { formatAmount } from "../api/client";
import { FAILED_STATUSES, SUCCESS_STATUSES, type HistoryRecord } from "../api/history";
import { planLabel, regionLabel } from "../plans";
import { STATUS_LABELS, statusColor } from "./OrderSummary";

export function HistoryTable({ items }: { items: HistoryRecord[] }) {
  if (items.length === 0) {
    return (
      <Text c="dimmed" ta="center" py="xl">
        还没有提取记录。
      </Text>
    );
  }
  return (
    <>
      <Text size="xs" c="dimmed" mb="xs">
        记录仅保存在当前浏览器，最多 50 条。
      </Text>
      <Table.ScrollContainer minWidth={640}>
        <Table verticalSpacing="sm" highlightOnHover>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>状态</Table.Th>
              <Table.Th>套餐</Table.Th>
              <Table.Th>地区</Table.Th>
              <Table.Th>金额</Table.Th>
              <Table.Th>时间</Table.Th>
              <Table.Th>付款链接</Table.Th>
              <Table.Th>订单号</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((item) => {
              const failed = FAILED_STATUSES.includes(item.status);
              const label = SUCCESS_STATUSES.includes(item.status)
                ? "成功"
                : failed
                  ? "失败"
                  : (STATUS_LABELS[item.status] ?? item.status);
              return (
                <Table.Tr key={item.id}>
                  <Table.Td>
                    <Badge color={statusColor(item.status)} variant="light">
                      {label}
                    </Badge>
                    {failed && item.error && (
                      <Text size="xs" c="red" mt={4} maw={260}>
                        {item.error}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td>{planLabel(item.plan)}</Table.Td>
                  <Table.Td>{regionLabel(item.country)}</Table.Td>
                  <Table.Td>{formatAmount(item.amount, item.currency) ?? "-"}</Table.Td>
                  <Table.Td>
                    <Text size="sm" style={{ whiteSpace: "nowrap" }}>
                      {new Date(item.at).toLocaleString()}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    {item.checkout_url ? (
                      <Group gap={4} wrap="nowrap">
                        <CopyButton value={item.checkout_url} timeout={1600}>
                          {({ copied, copy }) => (
                            <Tooltip label={copied ? "已复制" : "复制付款链接"}>
                              <ActionIcon onClick={copy} variant={copied ? "filled" : "light"}
                                color={copied ? "teal" : undefined} size="sm" aria-label="复制付款链接">
                                {copied ? <IconCheck size={14} /> : <IconCopy size={14} />}
                              </ActionIcon>
                            </Tooltip>
                          )}
                        </CopyButton>
                        <Tooltip label="打开付款链接">
                          <ActionIcon component="a" href={item.checkout_url} target="_blank" rel="noreferrer"
                            variant="light" size="sm" aria-label="打开付款链接">
                            <IconExternalLink size={14} />
                          </ActionIcon>
                        </Tooltip>
                      </Group>
                    ) : (
                      <Text size="xs" c="dimmed">—</Text>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Code>{item.id.slice(0, 8)}</Code>
                  </Table.Td>
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </>
  );
}
