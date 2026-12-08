"""Service prompt keys.

These keys are *predefined* and used by services to locate prompts.
Admins can configure the prompt *content* in DB, but cannot invent new keys.
"""

# Add new keys here as the platform grows.
SERVICE_PROMPT_KEYS: tuple[str, ...] = (
    'analyze_agent_from_monitoring',
    'code_assistant',
    'configure_node_with_ai',
    'decision_assistant',
    'edit_application_draft',
    'edit_pipeline_draft',
    'edit_project_context_draft',
    'edit_skill_draft',
    'enhance_agent_from_eval',
    'generate_application_draft',
    'generate_eval_dimensions',
    'generate_pipeline_draft',
    'generate_schedule_draft',
    'llm_system_assistant',
    'llm_task_assistant',
    'mermaid_quick_fix',
    'pipeline_authoring_reference',
    'pipeline_node_build',
    'pipeline_node_edit',
    'pipeline_node_spec_agent',
    'pipeline_node_spec_code',
    'pipeline_node_spec_decision',
    'pipeline_node_spec_generic',
    'pipeline_node_spec_hitl',
    'pipeline_node_spec_llm',
    'pipeline_node_spec_mcp',
    'pipeline_node_spec_printer',
    'pipeline_node_spec_router',
    'pipeline_node_spec_state_modifier',
    'pipeline_node_spec_toolkit',
    'printer_assistant',
    'project_context_generator',
    'router_assistant',
    'skill_generator',
    'state_modifier_assistant',
)
