# 官方元数据字段字典（Metadata Field Dictionary）

所有适用性表达式（`sop.applicability`、`checks[*].condition`、`clarifications[*].trigger_condition`）及 `$metadata.<path>` 参数引用**必须严格使用下表中的精确路径**（区分顶层字段与 `scenario.*` 嵌套路径），严禁自行猜测或省略 `scenario.` 前缀！

## 1. 顶层任务/申报字段（`$metadata.<field>`）

- `market` (string): 虚构市场，如 `Q`、`Q1`、`Q2`
- `category` (string): 类别，如 `桌面灯`、`组合支架`
- `power_mode` (string): 供电方式，如 `可充电`
- `declared_model` (string): 申报主型号（**注意：字段名是 `declared_model`，不是 `model`**）
- `old_model` (string): 原件旧型号
- `declared_bundle_model` (string): 零售套装整体型号
- `declared_component_models` (array[string]): 申报组件型号清单
- `declared_components` (array[object]): 组件明细，每项含 `component_id`、`model`、可选独立销售声明
- `declared_host_model` (string): 申报兼容主机型号
- `declared_generation` (integer): 明确申报代次数值
- `declared_color_name` (string): 颜色版本名称
- `declared_sizes` (array[string]): 尺寸版本清单
- `declared_detachable` (boolean): 配件是否可拆卸
- `declared_quantity` (integer): **申报数量**（**注意：字段名是 `declared_quantity`，不是 `quantity`**）
- `declared_min_age` (integer): 练习文案年龄下限
- `declared_capacity_ml` (number): 申报容量 (mL)
- `declared_height_cm` (number): 申报可调高度 (cm)
- `declared_length_mm` (number): 申报长度 (mm)
- `declared_width_mm` (number): 申报宽度 (mm)
- `declared_height_mm` (number): 申报高度 (mm)
- `package_longest_edge_mm` (number): 包装最长边 (mm)
- `declared_use` (string): 申报用途文案
- `declared_material_number` (string): 任务申报材料编号（用于跨源比较）
- `required_document_version` (string): 任务指定文件版本
- `language_mode` (string): 语言模式，取值 `"中文"`、`"英文"` 或 `"双语"`
- `required_faces` (array[string]): 规定检查面 ID
- `opening_face` (string): 开启面 ID
- `is_accessory` (boolean): 是否配件
- `sold_separately` (boolean): 是否独立销售（注：R009 独立销售条件使用 `scenario.independent_sale`）
- `reusable_case` (boolean): 是否采用可重复使用收纳盒
- `target_field` (string): 待核验目标字段名称（如 `"型号"`、`"材料编号"`，用于补图判断）
- `image_color_mode` (string): 图片颜色模式（如 `"grayscale"`）
- `expected_page_count` (integer): 文件规定总页数 N
- `withdrawal_date` (string | null): 撤回日 (`YYYY-MM-DD`)
- `production_date` (string | null): 指定生产日 (`YYYY-MM-DD`)
- `exception_list` (array[object]): 例外清单（含 `sample_id`、`exception_rule_id`）
- `material_context` (object): 按 `material_id` 索引（含 `face_id`、`component_id`、`source_type`、`is_standard_front_view`、`document_id`）
- `opening_edges` (array[object]): 开启边坐标
- `opening_cut_lines` (array[object]): 开封切线坐标
- `designated_regions` (array[object]): 指定区域
- `review_date` (string): 任务顶层审核基准日期 (`$metadata.review_date`)

## 2. 嵌套场景字段（`scenario.*`，必须写完整点号路径）

- `scenario.has_outer_package` (boolean): 是否有外包装（**不能简写为 `has_outer_package`**）
- `scenario.is_single_pack` (boolean): 是否单包/单件装
- `scenario.is_multi_pack` (boolean): 是否多件装
- `scenario.is_mixed_size_set` (boolean): 是否混装/混合尺寸套装
- `scenario.is_magnetic_component` (boolean): 是否含磁性组件
- `scenario.has_powered_base` (boolean): 是否带供电底座
- `scenario.is_practice_box` (boolean): 是否练习盒
- `scenario.uses_tag` (boolean): 是否使用附签承载审核字段（R004）
- `scenario.independent_sale` (boolean): 是否申报独立销售（R009）
- `scenario.can_disassemble_in_storage` (boolean): 收纳时是否可拆解
- `scenario.one_item_per_use` (boolean): 是否单次仅使用一件
- `scenario.declared_mark_type` (string): 申报标记类型（**不能简写为 `mark_type`**，如 `"圆标"`）
- `scenario.declared_color_version` (string): 申报颜色版本（如 `"蓝色"`）
- `scenario.declared_state` (string): 申报状态字符串
