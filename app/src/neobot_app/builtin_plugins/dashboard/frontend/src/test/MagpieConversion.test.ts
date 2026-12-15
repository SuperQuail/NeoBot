import { describe, expect, it } from 'vitest';
import type { ModelItem } from '../api/types';
import { planMagpieConversion } from '../pages/config/assignmentModel';

const catalog = {
  error: '',
  models: [
    { id: 'deepseek/deepseek-chat', name: '深度求索', provider: 'deepseek', context_window: 65536 },
    { id: 'openai/shared-model', name: 'OpenAI', provider: 'openai' },
    { id: 'other/shared-model', name: 'Other', provider: 'other' },
    { id: 'group/fast', name: 'group/fast', provider: 'magpie' },
  ],
};

function model(overrides: Record<string, unknown>): ModelItem {
  return {
    model_ref: 'ref',
    provider: 'DeepSeek',
    model_name: 'deepseek-chat',
    model_type: 'chat',
    display_name: '主模型',
    ...overrides,
  };
}

describe('planMagpieConversion', () => {
  it('按模型名后缀匹配目录并保留引用名、显示名与已有设置', () => {
    const plan = planMagpieConversion(
      [
        model({
          model_ref: 'main',
          context_window: 0,
          entry: {
            model_ref: 'main',
            model_type: 'chat',
            display_name: '主模型',
            provider: 'DeepSeek',
            model_name: 'deepseek-chat',
            settings: { temperature: 0.7 },
          },
        }),
      ],
      catalog,
    );

    expect(plan.skipped).toEqual([]);
    expect(plan.items).toHaveLength(1);
    expect(plan.items[0]).toMatchObject({
      model_ref: 'main',
      from_provider: 'DeepSeek',
      from_model_name: 'deepseek-chat',
      to_model_name: 'deepseek/deepseek-chat',
    });
    expect(plan.items[0].entry).toMatchObject({
      model_ref: 'main',
      model_type: 'chat',
      display_name: '主模型',
      provider: 'magpie',
      model_name: 'deepseek/deepseek-chat',
      context_window: 65536,
      settings: { temperature: 0.7 },
    });
  });

  it('识别平台中文别名并优先同供应商匹配', () => {
    const plan = planMagpieConversion(
      [model({ provider: '深度求索', model_name: 'shared-model' })],
      {
        error: '',
        models: [
          { id: 'openai/shared-model', name: 'OpenAI', provider: 'openai' },
          { id: 'deepseek/shared-model', name: 'DeepSeek', provider: 'deepseek' },
        ],
      },
    );

    expect(plan.items).toHaveLength(1);
    expect(plan.items[0].to_model_name).toBe('deepseek/shared-model');
  });

  it('多个不同 id 并列匹配时跳过，已托管与路由组也不参与', () => {
    const plan = planMagpieConversion(
      [
        model({ model_ref: 'ambig', provider: 'Unknown', model_name: 'shared-model' }),
        model({ model_ref: 'done', is_magpie: true, model_name: 'deepseek/deepseek-chat' }),
        model({ model_ref: 'group-ref', model_name: 'fast' }),
      ],
      catalog,
    );

    expect(plan.items).toEqual([]);
    expect(plan.skipped.map((item) => item.model_ref)).toEqual(['ambig', 'group-ref']);
  });
});
