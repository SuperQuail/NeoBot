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
      from_ref: 'main',
      model_ref: 'deepseek-deepseek-chat',
      reuse: false,
      from_provider: 'DeepSeek',
      from_model_name: 'deepseek-chat',
      to_model_name: 'deepseek/deepseek-chat',
    });
    expect(plan.items[0].entry).toMatchObject({
      model_ref: 'deepseek-deepseek-chat',
      model_type: 'chat',
      display_name: '主模型',
      provider: 'magpie',
      model_name: 'deepseek/deepseek-chat',
      context_window: 65536,
      settings: { temperature: 0.7 },
    });
    expect(plan.deleted_refs).toEqual(['main']);
  });

  it('同步把 assignments 中的旧引用名替换为 Magpie 新引用名', () => {
    const plan = planMagpieConversion(
      [
        model({ model_ref: 'main' }),
        model({ model_ref: 'vision', model_type: 'vision', model_name: 'vision-model' }),
      ],
      catalog,
      {
        roles: { primary_chat_model: 'main', vision_model: 'vision' },
        creator_image_models: [],
      },
    );

    expect(plan.assignmentsChanged).toBe(true);
    expect(plan.assignments).toEqual({
      primary_chat_model: 'deepseek-deepseek-chat',
      vision_model: 'vision',
      creator_image_models: [],
    });
    expect(plan.deleted_refs).toEqual(['main']);
  });

  it('复用已有 Magpie 条目时直接改引用并删除旧原生条目', () => {
    const plan = planMagpieConversion(
      [
        model({ model_ref: 'old-native' }),
        model({
          model_ref: 'existing-magpie',
          is_magpie: true,
          provider: 'magpie',
          model_name: 'deepseek/deepseek-chat',
        }),
      ],
      catalog,
      {
        roles: { primary_chat_model: 'old-native' },
        creator_image_models: [],
      },
    );

    expect(plan.items).toHaveLength(1);
    expect(plan.items[0]).toMatchObject({
      from_ref: 'old-native',
      model_ref: 'existing-magpie',
      reuse: true,
    });
    expect(plan.assignments.primary_chat_model).toBe('existing-magpie');
    expect(plan.deleted_refs).toEqual(['old-native']);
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
