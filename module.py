from pylon.core.tools import log
from pylon.core.tools import module

from tools import this, openapi_registry

from .models.pd.registry import clear_config_type_registry
from .generation_column import ensure_generation_column
from .local_tools import db
from .environment_settings_seed import ensure_default_environment_settings
from .service_prompt_seed import ensure_default_service_prompts
from .oauth_app_seed import ensure_default_oauth_app

class Module(module.ModuleModel):
    """ Configurations plugin module """
    def __init__(self, context, descriptor):
        self.context = context
        self.descriptor = descriptor

    def init(self):
        log.info('Initializing configurations plugin')
        self.descriptor.init_all()
        # The mapped generation column must exist before any query touches Configuration (#6943)
        try:
            ensure_generation_column(db)
        except Exception as e:  # pylint: disable=W0703
            log.error(f'configuration.generation guard failed: {e}')

    def ready(self):
        self.reconfig()
        log.info('Ensuring default service prompts are present')
        try:
            ensure_default_service_prompts()
        except Exception as e:
            log.warning(f'Failed to ensure default service prompts: {e}')

        log.info('Ensuring default environment settings are present')
        try:
            ensure_default_environment_settings()
        except Exception as e:
            log.warning(f'Failed to ensure default environment settings: {e}')

        log.info('Ensuring the default OAuth app is present')
        ensure_default_oauth_app(self.descriptor.config)

        self._register_openapi()
        self._register_admin_tasks()

    def reconfig(self):
        from .models.pd.oauth_app import allow_http_instance_urls
        allow_http_instance_urls(((self.descriptor.config or {}).get('oauth_apps') or {}).get('allow_http_instance_url'))

    def _register_openapi(self):
        """Register API endpoints with OpenAPI registry."""
        from .api import v2 as api_v2
        openapi_registry.register_plugin(
            plugin_name="configurations",
            version=self.descriptor.metadata.get("version", "1.0.0"),
            description="Configuration management for integrations, LLM models, and services",
            api_module=api_v2,
        )

    @staticmethod
    def _wrap_admin_task(method_cls, method_name, module_instance):
        """Create a plain function wrapper that preserves the original docstring.

        Pylon wraps @web.method() as functools.partial(func, module).
        The admin UI unwraps partials via .args[0] which lands on the
        module instance instead of the function, losing the docstring.
        """
        original = getattr(method_cls, method_name)

        def wrapper(*args, **kwargs):
            return original(module_instance, *args, **kwargs)

        wrapper.__doc__ = original.__doc__
        wrapper.__name__ = method_name
        return wrapper

    def _register_admin_tasks(self):
        try:
            from .methods.admin_tasks import Method  # pylint: disable=C0415
            task = self._wrap_admin_task(Method, "migrate_configuration_data_alita_title", self)
            this.for_module("admin").module.register_admin_task(
                "migrate_configuration_data_alita_title", task
            )
            danger_sanitize_secrets = self._wrap_admin_task(Method, "danger_sanitize_secrets_with_value", self)
            this.for_module("admin").module.register_admin_task(
                "danger_sanitize_secrets_with_value", danger_sanitize_secrets
            )
            migrate_eval_dim_prompt = self._wrap_admin_task(
                Method, "migrate_service_prompt_generate_eval_dimensions", self
            )
            this.for_module("admin").module.register_admin_task(
                "migrate_service_prompt_generate_eval_dimensions", migrate_eval_dim_prompt
            )
            add_generation = self._wrap_admin_task(Method, "add_configuration_generation_column", self)
            this.for_module("admin").module.register_admin_task(
                "add_configuration_generation_column", add_generation, group="R-2.0.8",
            )
            migrate_project_context_prompts = self._wrap_admin_task(
                Method, "migrate_service_prompt_project_context", self
            )
            this.for_module("admin").module.register_admin_task(
                "migrate_service_prompt_project_context", migrate_project_context_prompts, group="R-2.0.8",
            )
            migrate_pipeline_prompts = self._wrap_admin_task(
                Method, "migrate_service_prompt_pipeline_authoring", self
            )
            this.for_module("admin").module.register_admin_task(
                "migrate_service_prompt_pipeline_authoring", migrate_pipeline_prompts, group="R-2.0.9",
            )
            migrate_application_draft_prompts = self._wrap_admin_task(
                Method, "migrate_service_prompt_application_draft", self
            )
            this.for_module("admin").module.register_admin_task(
                "migrate_service_prompt_application_draft", migrate_application_draft_prompts,
                group="R-2.0.9",
            )
            migrate_pipeline_draft_starters = self._wrap_admin_task(
                Method, "migrate_service_prompt_pipeline_draft_starters", self
            )
            this.for_module("admin").module.register_admin_task(
                "migrate_service_prompt_pipeline_draft_starters", migrate_pipeline_draft_starters,
                group="R-2.1.0",
            )
        except Exception as e:
            log.exception("Failed to register admin tasks: %s", e)

    def _unregister_admin_tasks(self):
        try:
            this.for_module("admin").module.unregister_admin_task(
                "migrate_configuration_data_alita_title", self.migrate_configuration_data_alita_title
            )
            this.for_module("admin").module.unregister_admin_task(
                "danger_sanitize_secrets_with_value", self.danger_sanitize_secrets_with_value
            )
            this.for_module("admin").module.unregister_admin_task(
                "migrate_service_prompt_generate_eval_dimensions",
                self.migrate_service_prompt_generate_eval_dimensions,
            )
            this.for_module("admin").module.unregister_admin_task(
                "add_configuration_generation_column", self.add_configuration_generation_column
            )
            this.for_module("admin").module.unregister_admin_task(
                "migrate_service_prompt_project_context", self.migrate_service_prompt_project_context
            )
            this.for_module("admin").module.unregister_admin_task(
                "migrate_service_prompt_pipeline_authoring", self.migrate_service_prompt_pipeline_authoring
            )
            this.for_module("admin").module.unregister_admin_task(
                "migrate_service_prompt_application_draft", self.migrate_service_prompt_application_draft
            )
            this.for_module("admin").module.unregister_admin_task(
                "migrate_service_prompt_pipeline_draft_starters",
                self.migrate_service_prompt_pipeline_draft_starters,
            )
        except Exception as e:
            log.exception("Failed to unregister admin tasks: %s", e)

    def deinit(self):
        log.info('De-initializing configurations plugin')
        self._unregister_admin_tasks()
        clear_config_type_registry()
