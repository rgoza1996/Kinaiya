import 'dart:async';

import 'package:flutter/material.dart';

import '../api/agent_model_settings.dart';
import '../api/agent_model_client.dart';
import '../api/agent_runtime_settings.dart';
import '../api/agent_workspace.dart';
import '../api/client.dart';
import '../api/models.dart' show ContentScope;
import '../config/options_navigation.dart';
import '../distribution/build_identity.dart';
import '../distribution/release_panel.dart';
import '../presentation/controller.dart';
import '../state/app_state.dart';
import '../state/agent_model_writes.dart';
import 'converse_memory.dart';
import 'converse_tools.dart';
import 'design_tokens.dart';
import 'mcp_settings.dart';
import 'options_model_editor.dart';
import 'options_openrouter.dart';
import 'options_runtime_editor.dart';
import 'options_subsystems.dart';
import 'options_workspace_settings.dart';
import 'options_capabilities.dart';
import 'agent_runtime_writes.dart';
import 'options_provider_editor.dart';
import 'options_tool_permissions.dart';
import 'options_authorizations.dart';
import 'options_agent_advice.dart';
import 'options_converse_model.dart';
import 'options_stt_model.dart';
import 'options_tts_model.dart';
import 'options_decisions_model.dart';
import 'options_auxiliary_routes.dart';
import 'options_context_history.dart';
import 'presentation_settings.dart';
import 'settings_controls.dart';
import 'setup_dialog.dart';
import 'visual_theme.dart';
import 'widgets.dart';
import 'motion_transition.dart';

class OptionsWorkspace extends StatefulWidget {
  const OptionsWorkspace({
    super.key,
    required this.state,
    required this.presentation,
    required this.converseControls,
    required this.onClose,
    this.initialPage = OptionsPage.overview,
    this.startNewProvider = false,
  });
  final AppState state;
  final PresentationController presentation;
  final ConverseViewControls converseControls;
  final VoidCallback onClose;
  final OptionsPage initialPage;
  final bool startNewProvider;
  @override
  State<OptionsWorkspace> createState() => _OptionsWorkspaceState();
}

class _OptionsWorkspaceState extends State<OptionsWorkspace> {
  int _openRouterChanges = 0;
  late OptionsPage _page;
  OptionsPage? _recentPage;
  String? _harness;
  String? _auxiliaryPurpose;
  String _query = '';
  String? _lastSearchQuery;
  final _search = TextEditingController();
  final _scaffold = GlobalKey<ScaffoldState>();
  Map<String, Object?>? _agent;
  AgentModelsSnapshot? _models;
  AgentRuntimeSnapshot? _runtime;
  AgentRuntimeWriteScope? _runtimeScope;
  OptionsRuntimeDraft? _legacyRuntimeDraft;
  OptionsRuntimeDraft? get _runtimeDraft =>
      _runtimeScope?.draft ?? _legacyRuntimeDraft;
  String? _modelError, _runtimeError, _notice;
  ({AgentModelApi owner, String backendId, String text})? _modelNotice;
  bool _loading = false, _savingPreference = false;
  late bool _startNewProvider;
  int _read = 0, _connection = -1;

  PendingAgentModelChange? get _pending {
    final api = widget.state.client?.modelSettings;
    return api == null
        ? null
        : agentModelWrites.visible(api, _models?.writeAuthority);
  }

  String? get _visibleModelNotice {
    final notice = _modelNotice, api = widget.state.client?.modelSettings;
    return notice != null &&
            api != null &&
            api.sameOwner(notice.owner) &&
            _models?.writeAuthority?.backendId == notice.backendId
        ? notice.text
        : null;
  }

  bool get _modelBusy =>
      _loading ||
      _pending != null ||
      _models?.writeAuthority?.writable != true ||
      widget.state.client?.modelSettings.hasCapacity != true;
  String? get _modelReadOnlyReason => _models == null
      ? null
      : _models!.writeAuthority == null
      ? 'Model settings are read-only. This host does not advertise supported bound writes.'
      : !_models!.writeAuthority!.writable
      ? 'Model settings are read-only. This host instance no longer owns model writes.'
      : null;
  PendingAgentRuntimeChange? get _runtimePending => _runtimeScope?.pending;
  bool get _runtimeBusy =>
      _loading ||
      _runtimePending != null ||
      _runtime?.writeAuthority?.writable != true ||
      _runtimeScope == null ||
      widget.state.client?.runtimeSettings.hasCapacity != true;
  String? get _runtimeReadOnlyReason => _runtime == null
      ? null
      : _runtime!.writeAuthority == null
      ? 'Execution settings are read-only. This host does not advertise supported bound writes.'
      : !_runtime!.writeAuthority!.writable
      ? 'Execution settings are read-only. This host instance no longer owns execution writes.'
      : _runtimeScope == null
      ? 'Execution settings are read-only. Resolve or review retained drafts before opening another settings scope.'
      : null;

  @override
  void initState() {
    super.initState();
    _startNewProvider = widget.startNewProvider;
    _page = widget.initialPage;
    _connection = widget.state.connectionGeneration;
    widget.state.addListener(_changed);
    agentModelWrites.addListener(_modelWritesChanged);
    agentRuntimeWrites.addListener(_modelWritesChanged);
    widget.presentation.addListener(_presentationChanged);
    // Catalog refresh notifies the shared shell, so start after this mount.
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) _refresh();
    });
  }

  @override
  void didUpdateWidget(covariant OptionsWorkspace oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (!identical(oldWidget.state, widget.state)) {
      oldWidget.state.removeListener(_changed);
      widget.state.addListener(_changed);
      _harness = null;
      _runtimeScope = null;
      _legacyRuntimeDraft = null;
      _connection = widget.state.connectionGeneration;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) _refresh();
      });
    }
    if (!identical(oldWidget.presentation, widget.presentation)) {
      oldWidget.presentation.removeListener(_presentationChanged);
      widget.presentation.addListener(_presentationChanged);
    }
    if (oldWidget.initialPage != widget.initialPage) {
      _select(widget.initialPage);
    }
  }

  @override
  void dispose() {
    _read++;
    _search.dispose();
    widget.state.removeListener(_changed);
    agentModelWrites.removeListener(_modelWritesChanged);
    agentRuntimeWrites.removeListener(_modelWritesChanged);
    widget.presentation.removeListener(_presentationChanged);
    super.dispose();
  }

  void _changed() {
    if (!mounted) return;
    if (_connection != widget.state.connectionGeneration) {
      _harness = null;
      _refresh();
    } else {
      setState(() {});
    }
  }

  void _modelWritesChanged() {
    if (mounted) setState(() {});
  }

  void _presentationChanged() {
    if (mounted) setState(() {});
  }

  Future<void> _refresh() async {
    final owner = widget.state, api = widget.state.client;
    final generation = owner.connectionGeneration, request = ++_read;
    _connection = generation;
    setState(() {
      _agent = null;
      _models = null;
      _runtime = null;
      _runtimeScope = null;
      _legacyRuntimeDraft = null;
      _modelError = _runtimeError = null;
      _loading = api != null;
    });
    if (api == null) return;
    bool current() =>
        mounted &&
        identical(owner, widget.state) &&
        request == _read &&
        owner.ownsConnection(generation, api);
    // Independently failing services retain their own unknown state.
    final reads = <Future<void>>[
      () async {
        try {
          final result = await api.agentOptions();
          if (result['schema_version'] != '1.0' ||
              (result['provider'] != null && result['provider'] is! Map) ||
              result['permissions'] is! Map ||
              result['tools'] is! List) {
            throw const FormatException();
          }
          AgentModelsSnapshot? models;
          AgentRuntimeSnapshot? runtime;
          String? modelError, runtimeError;
          try {
            if (result['models'] != null) {
              models = AgentModelsSnapshot.fromJson(result['models']);
            }
          } catch (_) {
            modelError = 'Agent model settings could not be read.';
          }
          try {
            if (result['runtime_settings'] != null) {
              runtime = AgentRuntimeSnapshot.fromJson(
                result['runtime_settings'],
              );
            }
          } catch (_) {
            runtimeError = 'Agent execution settings could not be read.';
          }
          if (current()) {
            setState(() {
              _agent = result;
              _models = models;
              _modelError = modelError;
              _runtime = runtime;
              _runtimeError = runtimeError;
              if (runtime != null) {
                _runtimeScope = agentRuntimeWrites.open(
                  api.runtimeSettings,
                  runtime,
                );
                if (_runtimeScope == null) {
                  _legacyRuntimeDraft = AgentRuntimeDraft(runtime);
                }
              }
            });
          }
        } catch (_) {
          if (current()) {
            setState(
              () => _modelError =
                  'Agent options could not be read. Check the host connection and version.',
            );
          }
        }
      }(),
      owner.refreshAgentHarnesses(),
    ];
    await Future.wait(reads);
    if (current()) setState(() => _loading = false);
  }

  void _select(OptionsPage page, {bool fromSearch = false}) {
    final previousQuery = _query.trim();
    _scaffold.currentState?.closeDrawer();
    setState(() {
      if (page != OptionsPage.overview) {
        _recentPage = page;
      }
      _page = page;
      _harness = null;
      _lastSearchQuery = fromSearch && previousQuery.isNotEmpty
          ? previousQuery
          : null;
      _query = '';
      _search.clear();
    });
  }

  void _restoreSearch({required bool wide}) {
    final saved = _lastSearchQuery;
    if (saved == null || saved.isEmpty) return;
    setState(() {
      _query = saved;
      _search.value = TextEditingValue(
        text: saved,
        selection: TextSelection.collapsed(offset: saved.length),
      );
    });
    if (!wide) {
      _scaffold.currentState?.openDrawer();
    }
  }

  OptionsCategory? get _category {
    for (final item in optionsCategories) {
      if (item.pages.contains(_page)) return item;
    }
    return null;
  }

  String get _pageTitle {
    if (_harness != null) {
      for (final row in widget.state.agentHarnesses) {
        if (row.versionId == _harness) return '${row.name} · Model settings';
      }
      return 'Unavailable harness · Model settings';
    }
    return _page.label;
  }

  Future<void> _preference(PresentationPreferences value) async {
    if (_savingPreference) return;
    final controller = widget.presentation;
    setState(() {
      _savingPreference = true;
      _notice = null;
    });
    try {
      await controller.setPreferences(value);
    } catch (_) {
      if (mounted) {
        setState(
          () => _notice = 'This preference could not be confirmed as saved.',
        );
      }
    } finally {
      if (mounted) setState(() => _savingPreference = false);
    }
  }

  Future<void> _saveModel(
    String? profile,
    String? reasoning, {
    String? auxiliaryTask,
    AgentCatalogBinding? catalogBinding,
  }) async {
    final api = widget.state.client?.modelSettings, models = _models;
    final authority = models?.writeAuthority;
    if (api == null || models == null || authority == null || _modelBusy) {
      return;
    }
    if (profile != null && catalogBinding != null) return;
    final request = AgentModelChange.fromJson({
      'schema_version': '1.1',
      'expected_backend': authority.backendId,
      'expected_instance': authority.instanceId,
      'expected_revision': models.revision,
      'idempotency_key': newIdempotencyKey(),
      'harness_version': _page == OptionsPage.harnesses ? _harness : null,
      'profile_id': profile,
      if (catalogBinding != null) 'catalog_binding': catalogBinding.toJson(),
      'reasoning': reasoning,
      if (auxiliaryTask != null) 'auxiliary_task': auxiliaryTask,
    });
    final operation = agentModelWrites.begin(api, authority, request);
    if (operation == null) {
      setState(
        () => _modelNotice = (
          owner: api,
          backendId: authority.backendId,
          text:
              'Model recovery capacity is full. Resolve an earlier save before starting another.',
        ),
      );
      return;
    }
    await _retryModel(operation);
  }

  Future<void> _modelResult(
    PendingAgentModelChange operation,
    Future<AgentModelOutcome?> Function() action,
  ) async {
    final owner = widget.state, api = owner.client;
    final generation = owner.connectionGeneration;
    if (api == null) return;
    final result = await action();
    if (!mounted ||
        !identical(owner, widget.state) ||
        !owner.ownsConnection(generation, api) ||
        _models?.writeAuthority?.backendId != operation.request.backendId ||
        result == null) {
      return;
    }
    setState(
      () => _modelNotice = (
        owner: api.modelSettings,
        backendId: operation.request.backendId,
        text: result == AgentModelOutcome.recorded
            ? 'The model save is confirmed. Current defaults are refreshed below.'
            : 'The host confirmed that the earlier save did not commit and can no longer apply. Review current values before saving again.',
      ),
    );
    await _refresh();
    if (mounted &&
        identical(owner, widget.state) &&
        owner.ownsConnection(generation, api)) {
      await owner.revalidateAgentInference();
    }
  }

  Future<void> _retryModel(PendingAgentModelChange operation) async {
    final api = widget.state.client?.modelSettings,
        authority = _models?.writeAuthority;
    if (api == null || !agentModelWrites.canRetry(operation, api, authority)) {
      return;
    }
    widget.state.invalidateAgentInference();
    await _modelResult(
      operation,
      () => agentModelWrites.retry(operation, api, authority),
    );
  }

  Future<void> _checkModelSave() async {
    final operation = _pending, api = widget.state.client?.modelSettings;
    if (operation == null || api == null) return;
    await _modelResult(
      operation,
      () => agentModelWrites.lookup(operation, api, _models?.writeAuthority),
    );
  }

  Future<void> _saveRuntime(OptionsRuntimeDraft draft) async {
    final api = widget.state.client?.runtimeSettings;
    final runtime = _runtime, scope = _runtimeScope, settings = draft.settings;
    final authority = runtime?.writeAuthority;
    if (api == null ||
        runtime == null ||
        scope == null ||
        authority == null ||
        settings == null ||
        _runtimeBusy ||
        runtime.busy ||
        !identical(scope.draft, draft) ||
        runtime.stateToken != draft.base.stateToken) {
      return;
    }
    final request = AgentRuntimeChange.fromJson({
      'schema_version': '1.1',
      'expected_backend': authority.backendId,
      'expected_instance': authority.instanceId,
      'expected_revision': runtime.revision,
      'expected_state': runtime.stateToken,
      'idempotency_key': newIdempotencyKey(),
      'settings': settings,
      'yolo': draft.yolo,
    });
    final operation = agentRuntimeWrites.begin(scope, api, request);
    if (operation == null) return;
    await _retryRuntime(operation);
  }

  Future<void> _runtimeAction(
    Future<AgentRuntimeOutcome?> Function() action,
  ) async {
    final owner = widget.state, api = owner.client;
    final generation = owner.connectionGeneration, scope = _runtimeScope;
    final outcome = await action();
    if (outcome != null &&
        mounted &&
        identical(owner, widget.state) &&
        identical(scope, _runtimeScope) &&
        api != null &&
        owner.ownsConnection(generation, api)) {
      await _refresh();
    }
  }

  Future<void> _retryRuntime(PendingAgentRuntimeChange operation) async {
    final api = widget.state.client?.runtimeSettings;
    if (api == null) return;
    await _runtimeAction(
      () => agentRuntimeWrites.retry(operation, api, _runtime?.writeAuthority),
    );
  }

  Future<void> _checkRuntimeSave() async {
    final api = widget.state.client?.runtimeSettings,
        operation = _runtimePending;
    if (api == null || operation == null) return;
    await _runtimeAction(
      () => agentRuntimeWrites.lookup(operation, api, _runtime?.writeAuthority),
    );
  }

  @override
  Widget build(BuildContext context) => LayoutBuilder(
    builder: (context, bounds) {
      final wide =
          (bounds.maxWidth - 24).clamp(0.0, double.infinity) /
              MediaQuery.textScalerOf(context).scale(1).clamp(1, 2) >=
          880;
      return Scaffold(
        key: _scaffold,
        backgroundColor: Theme.of(context).scaffoldBackgroundColor,
        drawer: wide ? null : Drawer(child: SafeArea(child: _navigation())),
        body: WorkspaceFrame(
          key: const ValueKey('options-workspace-frame'),
          inset: wide,
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              if (wide) SizedBox(width: 264, child: _navigation()),
              if (wide) const VerticalDivider(width: 1),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Padding(
                      padding: const EdgeInsets.fromLTRB(24, 20, 16, 12),
                      child: Row(
                        children: [
                          if (!wide)
                            IconButton(
                              tooltip: 'Options navigation',
                              icon: const Icon(Icons.menu),
                              onPressed: () =>
                                  _scaffold.currentState?.openDrawer(),
                            ),
                          Expanded(
                            child: Text(
                              _pageTitle,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: Theme.of(context).textTheme.headlineSmall
                                  ?.copyWith(fontWeight: FontWeight.w700),
                            ),
                          ),
                          IconButton(
                            tooltip: 'Refresh options',
                            onPressed: _loading ? null : _refresh,
                            icon: const Icon(Icons.refresh),
                          ),
                          IconButton(
                            key: const Key('settings-close'),
                            tooltip: 'Close options',
                            onPressed: widget.onClose,
                            icon: const Icon(Icons.close),
                          ),
                        ],
                      ),
                    ),
                    const Divider(
                      key: ValueKey('options-content-heading-divider'),
                      height: 1,
                    ),
                    if (_page != OptionsPage.overview)
                      _breadcrumbBar(wide: wide),
                    if (_loading) const LinearProgressIndicator(minHeight: 2),
                    if (_notice != null)
                      Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 24,
                          vertical: 8,
                        ),
                        child: Semantics(
                          liveRegion: true,
                          child: Text(_notice!),
                        ),
                      ),
                    if (_visibleModelNotice case final notice?)
                      Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 24,
                          vertical: 8,
                        ),
                        child: Semantics(liveRegion: true, child: Text(notice)),
                      ),
                    if (_pending case final pending?)
                      Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 24,
                          vertical: 8,
                        ),
                        child: DesignPanel(
                          padding: const EdgeInsets.all(12),
                          child: Wrap(
                            crossAxisAlignment: WrapCrossAlignment.center,
                            spacing: 12,
                            runSpacing: 8,
                            children: [
                              Text(pending.notice),
                              TextButton(
                                onPressed:
                                    agentModelWrites.canLookup(
                                      pending,
                                      widget.state.client!.modelSettings,
                                      _models?.writeAuthority,
                                    )
                                    ? _checkModelSave
                                    : null,
                                child: const Text('Check save status'),
                              ),
                              if (agentModelWrites.canRetry(
                                pending,
                                widget.state.client!.modelSettings,
                                _models?.writeAuthority,
                              ))
                                TextButton(
                                  onPressed: () => _retryModel(pending),
                                  child: const Text('Retry the same save'),
                                ),
                            ],
                          ),
                        ),
                      ),
                    if (_runtimeScope?.notice case final notice?)
                      Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 24,
                          vertical: 8,
                        ),
                        child: Semantics(liveRegion: true, child: Text(notice)),
                      ),
                    if (_runtimePending case final pending?)
                      Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 24,
                          vertical: 8,
                        ),
                        child: DesignPanel(
                          padding: const EdgeInsets.all(12),
                          child: Wrap(
                            crossAxisAlignment: WrapCrossAlignment.center,
                            spacing: 12,
                            runSpacing: 8,
                            children: [
                              Text(pending.notice),
                              TextButton(
                                onPressed:
                                    agentRuntimeWrites.canLookup(
                                      pending,
                                      widget.state.client!.runtimeSettings,
                                      _runtime?.writeAuthority,
                                    )
                                    ? _checkRuntimeSave
                                    : null,
                                child: const Text(
                                  'Check execution save status',
                                ),
                              ),
                              if (agentRuntimeWrites.canRetry(
                                pending,
                                widget.state.client!.runtimeSettings,
                                _runtime?.writeAuthority,
                              ))
                                TextButton(
                                  onPressed: () => _retryRuntime(pending),
                                  child: const Text(
                                    'Retry the same execution save',
                                  ),
                                ),
                            ],
                          ),
                        ),
                      ),
                    Expanded(
                      child: Padding(
                        padding: _page == OptionsPage.overview
                            ? EdgeInsets.zero
                            : EdgeInsets.fromLTRB(
                                wide ? 32 : 16,
                                8,
                                wide ? 32 : 16,
                                bounds.maxHeight < 520 ? 8 : 24,
                              ),
                        child: UiFadeTransition(
                          alignment: Alignment.topLeft,
                          enabled:
                              widget
                                  .presentation
                                  .preferences
                                  .animateTransitions &&
                              !widget.presentation.preferences.reducedMotion,
                          transitionKey: '${_page.name}:${_harness ?? ''}',
                          child: _content(),
                        ),
                      ),
                    ),
                  ],
                ),
              ),
            ],
          ),
        ),
      );
    },
  );

  Widget _breadcrumbBar({required bool wide}) {
    final category = _category;
    final scheme = Theme.of(context).colorScheme;
    final textTheme = Theme.of(context).textTheme;
    return Container(
      key: const ValueKey('options-breadcrumb-bar'),
      padding: EdgeInsets.symmetric(horizontal: wide ? 24 : 12, vertical: 2),
      decoration: BoxDecoration(
        color: scheme.surfaceContainerLowest,
        border: Border(bottom: BorderSide(color: scheme.outlineVariant)),
      ),
      child: SingleChildScrollView(
        scrollDirection: Axis.horizontal,
        child: Row(
          children: [
            TextButton.icon(
              key: const ValueKey('options-breadcrumb-all-settings'),
              style: TextButton.styleFrom(
                visualDensity: VisualDensity.compact,
                tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                minimumSize: Size.zero,
                padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
              ),
              onPressed: () => _select(OptionsPage.overview),
              icon: const Icon(Icons.arrow_back, size: 16),
              label: const Text('All settings'),
            ),
            if (category != null) ...[
              const SizedBox(width: 6),
              Text(
                '›',
                style: textTheme.labelLarge?.copyWith(
                  color: scheme.onSurfaceVariant,
                ),
              ),
              const SizedBox(width: 6),
              Text(
                category.label,
                key: const ValueKey('options-breadcrumb-category'),
                style: textTheme.labelLarge?.copyWith(
                  color: scheme.onSurfaceVariant,
                ),
              ),
            ],
            const SizedBox(width: 6),
            Text(
              '›',
              style: textTheme.labelLarge?.copyWith(
                color: scheme.onSurfaceVariant,
              ),
            ),
            const SizedBox(width: 6),
            Text(
              _pageTitle,
              key: const ValueKey('options-breadcrumb-page'),
              style: textTheme.labelLarge?.copyWith(
                fontWeight: FontWeight.w600,
              ),
            ),
            if (_lastSearchQuery case final savedQuery?) ...[
              const SizedBox(width: 12),
              TextButton.icon(
                key: const ValueKey('options-breadcrumb-return-search'),
                style: TextButton.styleFrom(
                  visualDensity: VisualDensity.compact,
                  tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                  minimumSize: Size.zero,
                  padding: const EdgeInsets.symmetric(
                    horizontal: 8,
                    vertical: 4,
                  ),
                ),
                onPressed: () => _restoreSearch(wide: wide),
                icon: const Icon(Icons.search, size: 16),
                label: Text('Back to search ("$savedQuery")'),
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _navigation() {
    final category = _category, searching = _query.trim().isNotEmpty;
    final searchResults = searching
        ? searchOptionsPages(_query)
        : const <OptionsSearchResult>[];
    return Material(
      color: Theme.of(context).colorScheme.surfaceContainerLow,
      child: SingleChildScrollView(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Padding(
              padding: const EdgeInsets.fromLTRB(20, 20, 20, 12),
              child: ConstrainedBox(
                constraints: const BoxConstraints(minHeight: 48),
                child: Align(
                  alignment: Alignment.centerLeft,
                  heightFactor: 1,
                  child: Text(
                    'Options',
                    style: Theme.of(context).textTheme.titleLarge,
                  ),
                ),
              ),
            ),
            const Divider(
              key: ValueKey('options-sidebar-heading-divider'),
              height: 1,
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(12, 16, 12, 0),
              child: TextField(
                key: const Key('settings-search'),
                controller: _search,
                maxLength: 128,
                decoration: InputDecoration(
                  hintText: 'Search options',
                  counterText: '',
                  prefixIcon: const Icon(Icons.search),
                  border: const OutlineInputBorder(),
                  suffixIcon: _query.isEmpty
                      ? null
                      : IconButton(
                          tooltip: 'Clear search',
                          onPressed: () => setState(() {
                            _query = '';
                            _search.clear();
                          }),
                          icon: const Icon(Icons.clear),
                        ),
                ),
                onChanged: (value) => setState(() => _query = value),
              ),
            ),
            const SizedBox(height: 12),
            Padding(
              padding: const EdgeInsets.all(8),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  if (searching) ...[
                    if (searchResults.isNotEmpty &&
                        searchResults.first.isPartial)
                      Padding(
                        padding: const EdgeInsets.fromLTRB(16, 4, 16, 4),
                        child: Text(
                          'Partial matches',
                          key: const ValueKey('options-search-partial-heading'),
                          style: Theme.of(context).textTheme.labelMedium
                              ?.copyWith(
                                color: Theme.of(
                                  context,
                                ).colorScheme.onSurfaceVariant,
                              ),
                        ),
                      ),
                    for (final result in searchResults)
                      ListTile(
                        key: ValueKey('options-search-${result.page.name}'),
                        title: Text(result.page.label),
                        subtitle: Text(
                          '${result.category.label} · ${result.page.description}',
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                        ),
                        leading: Icon(result.category.icon),
                        onTap: () => _select(result.page, fromSearch: true),
                      ),
                    if (searchResults.isEmpty)
                      const ListTile(
                        key: ValueKey('options-search-empty'),
                        title: Text('No matching options'),
                        subtitle: Text(
                          'Try searching by setting name, category, or keyword.',
                        ),
                      ),
                  ] else if (category != null) ...[
                    ListTile(
                      key: const Key('options-back'),
                      leading: const Icon(Icons.arrow_back),
                      title: const Text('All settings'),
                      subtitle: const Text(
                        'Back to Options overview',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                      ),
                      onTap: () => _select(OptionsPage.overview),
                    ),
                    const Divider(),
                    Padding(
                      padding: const EdgeInsets.fromLTRB(16, 4, 16, 4),
                      child: Text(
                        category.label,
                        key: const ValueKey('options-current-category'),
                        style: Theme.of(context).textTheme.labelLarge?.copyWith(
                          fontWeight: FontWeight.w700,
                          color: Theme.of(context).colorScheme.primary,
                        ),
                      ),
                    ),
                    for (final page in category.pages)
                      KinaiyaSidebarDestination(
                        key: ValueKey('options-${page.name}'),
                        selected: page == _page,
                        title: page.label,
                        onTap: () => _select(page),
                      ),
                    const Divider(),
                    Padding(
                      padding: const EdgeInsets.fromLTRB(16, 4, 16, 4),
                      child: Text(
                        'Other categories',
                        key: const ValueKey('options-other-categories-heading'),
                        style: Theme.of(context).textTheme.labelMedium
                            ?.copyWith(
                              color: Theme.of(
                                context,
                              ).colorScheme.onSurfaceVariant,
                            ),
                      ),
                    ),
                    for (final item in optionsCategories.where(
                      (item) => item != category,
                    ))
                      ListTile(
                        key: ValueKey(
                          'options-category-${item.pages.first.name}',
                        ),
                        dense: true,
                        leading: Icon(item.icon, size: 18),
                        title: Text(item.label),
                        onTap: () => _select(item.pages.first),
                      ),
                  ] else ...[
                    for (final item in optionsCategories)
                      ListTile(
                        key: ValueKey(
                          'options-category-${item.pages.first.name}',
                        ),
                        leading: Icon(item.icon, size: 20),
                        title: Text(item.label),
                        onTap: () => _select(item.pages.first),
                      ),
                  ],
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _overview() => LayoutBuilder(
    builder: (context, bounds) {
      final showCharacter = widget.presentation.preferences.showCharacter;
      final selection = widget.presentation.selected;
      return Stack(
        fit: StackFit.expand,
        children: [
          if (showCharacter)
            Positioned.fill(
              child: selection?.packageJson == null
                  ? Image.asset(
                      'assets/design/kinaiya-options-gear-v1.png',
                      key: const ValueKey('options-overview-artwork'),
                      semanticLabel:
                          'Kinaiya cradles a gear in front of the full moon',
                      width: double.infinity,
                      height: double.infinity,
                      fit: BoxFit.contain,
                    )
                  : Center(
                      child: MascotWidget(
                        pack: selection!.pack,
                        bundle: selection.bundle,
                        mood: 'idle',
                        size: bounds.biggest.shortestSide,
                      ),
                    ),
            ),
          Align(
            alignment: showCharacter ? Alignment.bottomLeft : Alignment.topLeft,
            child: SingleChildScrollView(
              padding: const EdgeInsets.all(20),
              child: _overviewShortcuts(),
            ),
          ),
        ],
      );
    },
  );

  Widget _overviewShortcuts() {
    final textTheme = Theme.of(context).textTheme;
    final scheme = Theme.of(context).colorScheme;
    final connected =
        widget.state.connected && widget.state.sessionAuthenticated;
    final statusHint = connected
        ? 'Connected to host · Jump to a common configuration area.'
        : 'Not connected to host · Configure connection, models, voice, or character.';
    final recent = _recentPage;
    return ConstrainedBox(
      constraints: const BoxConstraints(maxWidth: 680),
      child: DesignPanel(
        key: const ValueKey('options-overview-shortcuts'),
        padding: const EdgeInsets.all(16),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              'Quick setup shortcuts',
              style: textTheme.titleMedium?.copyWith(
                fontWeight: FontWeight.w700,
              ),
            ),
            const SizedBox(height: 4),
            Text(
              statusHint,
              key: const ValueKey('options-overview-status-hint'),
              style: textTheme.bodySmall?.copyWith(
                color: scheme.onSurfaceVariant,
              ),
            ),
            const SizedBox(height: 12),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: [
                OutlinedButton.icon(
                  key: const ValueKey('options-shortcut-connection'),
                  onPressed: () => _select(OptionsPage.connection),
                  icon: const Icon(Icons.link_outlined, size: 18),
                  label: Text(
                    connected ? 'Connection (Connected)' : 'Connection',
                  ),
                ),
                OutlinedButton.icon(
                  key: const ValueKey('options-shortcut-models'),
                  onPressed: () => _select(OptionsPage.models),
                  icon: const Icon(Icons.diamond_outlined, size: 18),
                  label: const Text('Models'),
                ),
                OutlinedButton.icon(
                  key: const ValueKey('options-shortcut-voice'),
                  onPressed: () => _select(OptionsPage.voice),
                  icon: const Icon(Icons.graphic_eq, size: 18),
                  label: const Text('Voice'),
                ),
                OutlinedButton.icon(
                  key: const ValueKey('options-shortcut-character'),
                  onPressed: () => _select(OptionsPage.character),
                  icon: const Icon(Icons.auto_awesome_outlined, size: 18),
                  label: const Text('Character'),
                ),
                if (recent != null &&
                    !const {
                      OptionsPage.connection,
                      OptionsPage.models,
                      OptionsPage.voice,
                      OptionsPage.character,
                    }.contains(recent))
                  OutlinedButton.icon(
                    key: const ValueKey('options-shortcut-recent'),
                    onPressed: () => _select(recent),
                    icon: const Icon(Icons.history, size: 18),
                    label: Text('Recent: ${recent.label}'),
                  ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _content() => switch (_page) {
    OptionsPage.overview => _overview(),
    OptionsPage.subsystems => _subsystems(),
    OptionsPage.agentAdvice => _agentAdvice(),
    OptionsPage.models => _modelDefaults(),
    OptionsPage.harnesses => _harnesses(),
    OptionsPage.providers => _providers(),
    OptionsPage.voice => _voice(),
    OptionsPage.audio => _audio(),
    OptionsPage.appearance => PresentationSettings(
      key: const ValueKey('options-appearance'),
      controller: widget.presentation,
      embedded: true,
      section: PresentationSection.appearance,
    ),
    OptionsPage.character => PresentationSettings(
      key: const ValueKey('options-character'),
      controller: widget.presentation,
      embedded: true,
      section: PresentationSection.character,
    ),
    OptionsPage.accessibility => PresentationSettings(
      key: const ValueKey('options-accessibility'),
      controller: widget.presentation,
      embedded: true,
      section: PresentationSection.accessibility,
    ),
    OptionsPage.connection => SetupDialog(
      key: const ValueKey('options-connection'),
      state: widget.state,
      embedded: true,
    ),
    OptionsPage.privacy => SetupDialog(
      key: const ValueKey('options-privacy'),
      state: widget.state,
      embedded: true,
      privacyOnly: true,
    ),
    OptionsPage.memory => ConverseMemoryDialog(
      state: widget.state,
      embedded: true,
    ),
    OptionsPage.context => OptionsContextHistory(
      state: widget.state,
      onProviders: () => _select(OptionsPage.providers),
    ),
    OptionsPage.integrations => McpSettings(
      state: widget.state,
      embedded: true,
    ),
    OptionsPage.agent => _agentSettings(),
    OptionsPage.permissions => _permissions(),
    OptionsPage.workspace || OptionsPage.execution => _runtimeSettings(),
    OptionsPage.tools ||
    OptionsPage.skills ||
    OptionsPage.plugins => _capabilities(),
    OptionsPage.data => _data(),
    OptionsPage.tasks => _tasks(),
    OptionsPage.resources => _resources(),
    OptionsPage.about => _scroll([
      _heading('Kinaiya'),
      const Text(
        'Local conversation. Independent work. Inspectable decisions.',
      ),
      const SizedBox(height: 24),
      // Release provenance and the explicit, user-initiated update check.
      const BuildAndUpdatesPanel(app: DistributedApp.kinaiya),
    ]),
  };

  Widget _subsystems() {
    final owner = widget.state, client = owner.client;
    final generation = owner.connectionGeneration;
    return _scroll([
      OptionsSubsystems(
        key: ObjectKey(client?.coreSubsystems),
        api: client?.coreSubsystems,
        active: () =>
            client != null && owner.ownsConnection(generation, client),
      ),
    ]);
  }

  Widget _agentAdvice() {
    final owner = widget.state, client = owner.client;
    final generation = owner.connectionGeneration;
    final api = client?.decisionsModels?.agentAdvice;
    return _scroll([
      OptionsAgentAdvice(
        key: ObjectKey(api),
        api: api,
        providers: client?.providers,
        active: () =>
            client != null && owner.ownsConnection(generation, client),
      ),
    ]);
  }

  Widget _scroll(List<Widget> children) => SingleChildScrollView(
    child: Align(
      alignment: Alignment.topLeft,
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 1100),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            for (final item in children)
              Padding(padding: const EdgeInsets.only(bottom: 16), child: item),
          ],
        ),
      ),
    ),
  );
  Widget _heading(String text) =>
      Text(text, style: Theme.of(context).textTheme.titleLarge);
  Widget _field(String label, String value) => Padding(
    padding: const EdgeInsets.symmetric(vertical: 8),
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          label,
          style: Theme.of(context).textTheme.labelLarge?.copyWith(
            color: Theme.of(context).colorScheme.onSurfaceVariant,
          ),
        ),
        const SizedBox(height: 6),
        SelectableText(value, semanticsLabel: value),
      ],
    ),
  );
  Widget _unavailable(String title, String detail) => DesignPanel(
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [_heading(title), const SizedBox(height: 8), Text(detail)],
    ),
  );
  List<Widget> get _errors => [
    if (widget.state.client == null)
      const Text('Connect to your host to inspect models and services.'),
    if (_modelError != null) Text(_modelError!),
    if (_runtimeError != null) Text(_runtimeError!),
  ];

  Widget _sectionSubheading({
    required Key key,
    required String title,
    required String subtitle,
  }) {
    final textTheme = Theme.of(context).textTheme;
    final scheme = Theme.of(context).colorScheme;
    return Column(
      key: key,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          title,
          style: textTheme.titleSmall?.copyWith(fontWeight: FontWeight.w700),
        ),
        const SizedBox(height: 2),
        Text(
          subtitle,
          style: textTheme.bodySmall?.copyWith(color: scheme.onSurfaceVariant),
        ),
      ],
    );
  }

  Widget _openRouter() {
    final owner = widget.state, client = widget.state.client;
    final generation = owner.connectionGeneration;
    bool current() =>
        mounted &&
        identical(widget.state, owner) &&
        client != null &&
        owner.ownsConnection(generation, client);
    return OptionsOpenRouter(
      key: ValueKey(('options-openrouter', client)),
      providers: client?.providers,
      converse: client?.converseModels,
      active: current,
      currentModel: owner.converseProvider?['model'] as String?,
      cloudAllowed: owner.selectedContentScope != ContentScope.localOnly,
      onOpenPrivacy: () => _select(OptionsPage.connection),
      onInvalidate: () {
        if (current()) owner.invalidateConverseInference();
      },
      onSettled: () async {
        if (client == null || !owner.ownsConnection(generation, client)) return;
        // The Converse model card below still shows the previous selection.
        if (mounted) setState(() => _openRouterChanges++);
        await owner.revalidateConverseInference(invalidate: false);
      },
    );
  }

  Widget _modelDefaults() {
    final owner = widget.state, client = widget.state.client;
    final generation = owner.connectionGeneration;
    bool current() =>
        mounted &&
        identical(widget.state, owner) &&
        client != null &&
        owner.ownsConnection(generation, client);
    bool ownsConnection() =>
        client != null && owner.ownsConnection(generation, client);
    return _scroll([
      Column(
        key: const ValueKey('models-group-overview'),
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          const Text(
            'Model defaults by role. Harness-specific choices live in Harness Customization.',
          ),
          const SizedBox(height: KinaiyaDesign.spaceSm),
          _modelRolesOverview(),
          if (_errors.isNotEmpty) ...[
            const SizedBox(height: KinaiyaDesign.spaceSm),
            DesignPanel(
              key: const ValueKey('models-group-status-errors'),
              padding: const EdgeInsets.all(KinaiyaDesign.spaceSm),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  for (var i = 0; i < _errors.length; i++) ...[
                    if (i > 0) const SizedBox(height: 4),
                    _errors[i],
                  ],
                ],
              ),
            ),
          ],
        ],
      ),
      Column(
        key: const ValueKey('models-group-primary-roles'),
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          _sectionSubheading(
            key: const ValueKey('models-subheading-primary'),
            title: 'Conversation, execution & routing models',
            subtitle:
                'Configure the primary model for each independent service owner.',
          ),
          const SizedBox(height: KinaiyaDesign.spaceSm),
          _openRouter(),
          const SizedBox(height: KinaiyaDesign.spaceSm),
          KeyedSubtree(
            key: const ValueKey('models-group-converse'),
            child: OptionsConverseModel(
              key: ValueKey((client, _openRouterChanges)),
              api: client?.converseModels,
              active: current,
              onInvalidate: () {
                if (current()) owner.invalidateConverseInference();
              },
              onSettled: () async {
                if (ownsConnection()) {
                  await owner.revalidateConverseInference(invalidate: false);
                }
              },
            ),
          ),
          const SizedBox(height: KinaiyaDesign.spaceSm),
          ConverseToolsSwitch(
            key: ValueKey((client?.converseModels, _openRouterChanges)),
            client: client,
            active: current,
          ),
          const SizedBox(height: KinaiyaDesign.spaceMd),
          Column(
            key: const ValueKey('models-group-agent-default'),
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              if (_modelReadOnlyReason case final reason?) ...[
                Padding(
                  padding: const EdgeInsets.only(bottom: KinaiyaDesign.spaceSm),
                  child: Text(reason),
                ),
              ],
              if (_models case final models?)
                OptionsModelEditor(
                  key: const ValueKey('agent-default-model-editor'),
                  models: models,
                  busy: _modelBusy,
                  onSave: _saveModel,
                  onSaveCatalog: (catalog, reasoning) =>
                      _saveModel(null, reasoning, catalogBinding: catalog),
                )
              else
                _unavailable(
                  'Agent default',
                  'Connect to an updated Agent host to manage model profiles.',
                ),
            ],
          ),
          const SizedBox(height: KinaiyaDesign.spaceMd),
          KeyedSubtree(
            key: const ValueKey('models-group-decisions'),
            child: OptionsDecisionsModel(
              key: ObjectKey(client?.decisionsModels),
              api: client?.decisionsModels,
              active: current,
              onInvalidate: () {
                if (current()) owner.invalidateDecisionsModelOptions();
              },
              onChanged: () {
                if (ownsConnection()) {
                  unawaited(owner.refreshDecisionsModelOptions());
                }
              },
            ),
          ),
        ],
      ),
      Column(
        key: const ValueKey('models-group-auxiliary'),
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          _sectionSubheading(
            key: const ValueKey('models-subheading-auxiliary'),
            title: 'Auxiliary task models & routing',
            subtitle:
                'Optional specialized models for background summarization, memory, and auxiliary routes.',
          ),
          const SizedBox(height: KinaiyaDesign.spaceSm),
          if (_models case final models?) ...[
            OptionsAuxiliaryModels(
              models: models,
              initialPurpose: _auxiliaryPurpose,
              onPurposeChanged: (value) => _auxiliaryPurpose = value,
              busy: _modelBusy,
              onSave: (purpose, profile, reasoning) =>
                  _saveModel(profile, reasoning, auxiliaryTask: purpose),
              onSaveCatalog: (purpose, catalog, reasoning) => _saveModel(
                null,
                reasoning,
                auxiliaryTask: purpose,
                catalogBinding: catalog,
              ),
            ),
            const SizedBox(height: KinaiyaDesign.spaceMd),
          ],
          OptionsAuxiliaryRoutes(
            key: ObjectKey(client?.auxiliaryRoutes),
            api: client?.auxiliaryRoutes,
            active: current,
          ),
        ],
      ),
    ]);
  }

  Widget _modelRolesOverview() {
    final owner = widget.state;
    final connected = owner.connected && owner.sessionAuthenticated;
    final converseInfo = owner.converseProvider;
    final converseModel = (converseInfo?['model'] as String?)?.trim();
    final converseProvider = (converseInfo?['provider'] as String?)?.trim();
    final converseLocal = converseInfo?['local'] == true;
    final converseSelection = converseModel != null && converseModel.isNotEmpty
        ? converseModel
        : 'Unavailable — configure below';
    final converseStatus = !connected
        ? 'Unavailable (not connected)'
        : !owner.converseOnline || converseInfo == null
        ? 'Unavailable · Configure Converse model below'
        : converseLocal
        ? 'Configured (${converseProvider ?? 'local'} · Local) · Readiness not pre-checked'
        : owner.converseInferenceAllowed
        ? 'Configured (${converseProvider ?? 'cloud'} · Cloud disclosure active) · Readiness not pre-checked'
        : 'Needs attention (${converseProvider ?? 'cloud'} · Cloud disclosure required)';

    final agentInfo =
        owner.agentProvider ??
        (_agent?['provider'] is Map
            ? (_agent!['provider'] as Map).cast<String, Object?>()
            : null);
    final agentSelection = _models != null
        ? _models!.bindingLabel(_models!.defaultBinding)
        : (agentInfo?['model'] as String?)?.trim().isNotEmpty == true
        ? (agentInfo!['model'] as String).trim()
        : 'Unavailable — configure below';
    final agentProvider = (agentInfo?['provider'] as String?)?.trim();
    final agentLocal = agentInfo?['local'] == true;
    final agentStatus = !connected
        ? 'Unavailable (not connected)'
        : !owner.agentOnline || (_models == null && agentInfo == null)
        ? 'Unavailable · Configure Agent model below'
        : agentInfo == null
        ? 'Configured on host · Readiness not pre-checked'
        : agentLocal
        ? 'Configured (${agentProvider ?? 'local'} · Local) · Readiness not pre-checked'
        : owner.agentInferenceAllowed
        ? 'Configured (${agentProvider ?? 'cloud'} · Cloud disclosure active) · Readiness not pre-checked'
        : 'Needs attention (${agentProvider ?? 'cloud'} · Cloud disclosure required)';

    final decisionsInfo = owner.decisionsModelOptions?.selectedInfo;
    final decisionsConfigured =
        owner.connection?.decisionsUrl != null &&
        owner.connection!.decisionsUrl!.trim().isNotEmpty;
    final decisionsSelection = decisionsInfo != null
        ? decisionsInfo.model
        : !connected || !decisionsConfigured
        ? 'Unavailable — configure Decisions URL'
        : 'Inspect in Decisions section below';
    final decisionsStatus = !connected
        ? 'Unavailable (not connected)'
        : !decisionsConfigured
        ? 'Unavailable · Configure Decisions URL in Connection'
        : decisionsInfo != null
        ? 'Declared (${decisionsInfo.provider} · ${decisionsInfo.local ? 'Local' : 'Cloud'}) · Readiness not pre-checked'
        : owner.decisionsModelOptionsStatus;

    final speechReachable = connected && owner.converseOnline;
    final sttSelection = speechReachable
        ? 'Configured in Audio & speech'
        : 'Unavailable — configure in Audio & speech';
    final sttStatus = !connected
        ? 'Unavailable (not connected)'
        : !owner.converseOnline
        ? 'Unavailable · Converse service unreachable'
        : 'Independent speech recognizer · Readiness not pre-checked';
    final ttsSelection = speechReachable
        ? 'Configured in Audio & speech'
        : 'Unavailable — configure in Audio & speech';
    final ttsStatus = !connected
        ? 'Unavailable (not connected)'
        : !owner.converseOnline
        ? 'Unavailable · Converse service unreachable'
        : 'Independent speech synthesizer · Readiness not pre-checked';

    return DesignPanel(
      key: const ValueKey('options-models-role-overview'),
      padding: const EdgeInsets.all(16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            'Independently configurable model roles',
            style: Theme.of(
              context,
            ).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w700),
          ),
          const SizedBox(height: 4),
          Text(
            'Each role has its own native owner and selection. Configured or declared models do not imply runtime readiness or cloud disclosure consent.',
            style: Theme.of(context).textTheme.bodySmall?.copyWith(
              color: Theme.of(context).colorScheme.onSurfaceVariant,
            ),
          ),
          const SizedBox(height: 12),
          _rolePurposeRow(
            roleKey: 'converse',
            title: 'Converse',
            purpose:
                'Handles live voice and text conversation responses with Kinaiya.',
            selection: converseSelection,
            status: converseStatus,
          ),
          const Divider(height: 16),
          _rolePurposeRow(
            roleKey: 'agent',
            title: 'Agent',
            purpose:
                'Plans and executes bounded background tasks, file edits, and tool calls.',
            selection: agentSelection,
            status: agentStatus,
          ),
          const Divider(height: 16),
          _rolePurposeRow(
            roleKey: 'decisions',
            title: 'Decisions',
            purpose:
                'Classifies conversation turns and timing for potential Agent handoff.',
            selection: decisionsSelection,
            status: decisionsStatus,
          ),
          const Divider(height: 16),
          _rolePurposeRow(
            roleKey: 'stt',
            title: 'Speech-to-text (STT)',
            purpose:
                'Transcribes spoken microphone audio into text before Converse processes it.',
            selection: sttSelection,
            status: sttStatus,
            actionLabel: 'Open Audio & speech',
            onAction: () => _select(OptionsPage.audio),
          ),
          const Divider(height: 16),
          _rolePurposeRow(
            roleKey: 'tts',
            title: 'Text-to-speech (TTS)',
            purpose: 'Synthesizes Kinaiya responses into spoken audio output.',
            selection: ttsSelection,
            status: ttsStatus,
            actionLabel: 'Open Audio & speech',
            onAction: () => _select(OptionsPage.audio),
          ),
        ],
      ),
    );
  }

  Widget _rolePurposeRow({
    required String roleKey,
    required String title,
    required String purpose,
    required String selection,
    required String status,
    String? actionLabel,
    VoidCallback? onAction,
  }) {
    final textTheme = Theme.of(context).textTheme;
    final scheme = Theme.of(context).colorScheme;
    return Column(
      key: ValueKey('model-role-card-$roleKey'),
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Wrap(
          alignment: WrapAlignment.spaceBetween,
          crossAxisAlignment: WrapCrossAlignment.center,
          spacing: 12,
          runSpacing: 4,
          children: [
            Text(
              title,
              style: textTheme.titleSmall?.copyWith(
                fontWeight: FontWeight.w600,
              ),
            ),
            if (actionLabel != null && onAction != null)
              TextButton(
                key: ValueKey('model-role-action-$roleKey'),
                onPressed: onAction,
                child: Text(actionLabel),
              ),
          ],
        ),
        const SizedBox(height: 2),
        Text(
          purpose,
          key: ValueKey('model-role-purpose-$roleKey'),
          style: textTheme.bodyMedium,
        ),
        const SizedBox(height: 4),
        Text(
          'Selection: $selection · Reported: $status',
          key: ValueKey('model-role-status-$roleKey'),
          style: textTheme.bodySmall?.copyWith(color: scheme.onSurfaceVariant),
        ),
      ],
    );
  }

  Widget _harnesses() {
    final owner = widget.state, client = widget.state.client;
    final generation = owner.connectionGeneration;
    bool current() =>
        mounted &&
        identical(widget.state, owner) &&
        client != null &&
        owner.ownsConnection(generation, client);
    final rows = widget.state.agentHarnesses;
    if (_harness != null) {
      AgentHarness? selected;
      for (final row in rows) {
        if (row.versionId == _harness) selected = row;
      }
      final harness = selected;
      return _scroll([
        Align(
          alignment: Alignment.centerLeft,
          child: TextButton.icon(
            onPressed: () => setState(() => _harness = null),
            icon: const Icon(Icons.arrow_back),
            label: const Text('All harnesses'),
          ),
        ),
        _heading(harness?.name ?? 'Harness unavailable'),
        _field('Harness version', _harness!),
        if (harness != null) Text(harness.description),
        ..._errors,
        if (_modelReadOnlyReason case final reason?) Text(reason),
        if (_models != null && harness != null && harness.selectable)
          OptionsModelEditor(
            key: ValueKey('model-editor-$_harness'),
            models: _models!,
            harness: _harness,
            busy: _modelBusy,
            onSave: _saveModel,
            onSaveCatalog: (catalog, reasoning) =>
                _saveModel(null, reasoning, catalogBinding: catalog),
          )
        else
          _unavailable(
            'Model settings unavailable',
            harness?.selectable == false
                ? 'This harness is not approved for new work. Model settings cannot promote it.'
                : 'Refresh the native harness catalog and model profiles.',
          ),
        if (_models != null && harness != null && harness.selectable)
          OptionsAuxiliaryModels(
            key: ValueKey('harness-auxiliary-$_harness'),
            models: _models!,
            initialPurpose: _auxiliaryPurpose,
            onPurposeChanged: (value) => _auxiliaryPurpose = value,
            harness: _harness,
            busy: _modelBusy,
            onSave: (purpose, profile, reasoning) =>
                _saveModel(profile, reasoning, auxiliaryTask: purpose),
            onSaveCatalog: (purpose, catalog, reasoning) => _saveModel(
              null,
              reasoning,
              auxiliaryTask: purpose,
              catalogBinding: catalog,
            ),
          ),
        OptionsAuxiliaryRoutes(
          key: ValueKey('harness-routes-$_harness-${identityHashCode(client)}'),
          api: client?.auxiliaryRoutes,
          active: current,
          harness: _harness,
          allowConfigure: harness != null && harness.selectable,
        ),
      ]);
    }
    return _scroll([
      const Text(
        'Choose the model used for new tasks in each registered harness.',
      ),
      ..._errors,
      if (widget.state.agentHarnessError != null)
        Text(widget.state.agentHarnessError!),
      if (widget.state.agentHarnessesLoading) const LinearProgressIndicator(),
      if (rows.isEmpty && !widget.state.agentHarnessesLoading)
        const Text(
          'No harness catalog is available. Example harnesses are not added to your host.',
        ),
      for (final row in rows)
        DesignPanel(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Expanded(child: _heading(row.name)),
                  OutlinedButton(
                    key: ValueKey('harness-edit-${row.versionId}'),
                    onPressed: () => setState(() => _harness = row.versionId),
                    child: const Text('Edit'),
                  ),
                ],
              ),
              const SizedBox(height: 8),
              Text(row.description),
              _field(
                'Model setting',
                _models == null
                    ? 'Unavailable'
                    : _models!.harnesses.containsKey(row.versionId)
                    ? 'Custom · ${_models!.bindingLabel(_models!.effective(row.versionId))}'
                    : 'Inherits Agent default',
              ),
              Text('${row.kind} · ${row.eligibility}'),
            ],
          ),
        ),
    ]);
  }

  Widget _providers() {
    final client = widget.state.client;
    final generation = widget.state.connectionGeneration;
    return _scroll([
      _openRouter(),
      const SizedBox(height: KinaiyaDesign.spaceSm),
      OptionsProviderEditor(
        startNewProfile: _startNewProvider,
        onNewProfileStarted: () => _startNewProvider = false,
        key: ObjectKey(client),
        api: client?.providers,
        active: () =>
            mounted &&
            identical(widget.state.client, client) &&
            widget.state.connectionGeneration == generation,
      ),
    ]);
  }

  Widget _voice() => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      Expanded(
        child:
            widget.converseControls.buildVoiceOptions?.call() ??
            Align(
              alignment: Alignment.topLeft,
              child: DesignPanel(
                key: const ValueKey('voice-group-unavailable'),
                padding: const EdgeInsets.all(KinaiyaDesign.spaceMd),
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      'Voice & microphone detection',
                      style: Theme.of(context).textTheme.titleSmall?.copyWith(
                        fontWeight: FontWeight.w700,
                      ),
                    ),
                    const SizedBox(height: KinaiyaDesign.spaceSm),
                    const Text(
                      'Voice options are unavailable until the Converse view is mounted.',
                    ),
                  ],
                ),
              ),
            ),
      ),
    ],
  );
  Widget _audio() {
    final owner = widget.state, client = owner.client;
    final generation = owner.connectionGeneration;
    return _scroll([
      const Text('Speech providers remain independent of the dialogue model.'),
      ..._errors,
      OptionsSttModel(
        key: ObjectKey(client?.sttModels),
        api: client?.sttModels,
        active: () =>
            mounted &&
            identical(widget.state, owner) &&
            client != null &&
            owner.ownsConnection(generation, client),
      ),
      OptionsTtsModel(
        key: ObjectKey(client?.ttsModels),
        api: client?.ttsModels,
        active: () =>
            mounted &&
            identical(widget.state, owner) &&
            client != null &&
            owner.ownsConnection(generation, client),
      ),
      const Text(
        'This host currently accepts text dialogue through transcription. Direct audio input and disabling transcription require a compatible native pipeline.',
      ),
    ]);
  }

  Widget _agentSettings() => _scroll([
    const Text(
      'Trusted Agent runtime. Generated context selectors do not replace permissions or the protected core.',
    ),
    ..._errors,
    _field(
      'Default model',
      _agent?['provider'] is Map
          ? '${(_agent!['provider'] as Map)['model']}'
          : 'Unavailable',
    ),
    _field(
      'Task step limit',
      _agent?['max_steps']?.toString() ?? 'Unavailable',
    ),
    const Text(
      'Model defaults and harness overrides are in Models & providers. '
      'Execution contains task step and native command limits.',
    ),
  ]);
  Widget _permissions() {
    final owner = widget.state, client = widget.state.client;
    final generation = owner.connectionGeneration;
    final permissions = _agent?['permissions'];
    final snapshot = _runtime, draft = _runtimeDraft;
    return _scroll([
      OptionsToolPermissions(
        key: ObjectKey(client),
        api: client?.toolPermissions,
        active: () =>
            mounted &&
            identical(widget.state, owner) &&
            client != null &&
            owner.ownsConnection(generation, client),
        currentSessionId: owner.agentSession?.sessionId,
        currentTaskIds: owner.tasks.map((task) => task.taskId).toList(),
      ),
      OptionsAuthorizations(
        key: ObjectKey(client),
        api: client?.toolPermissions,
        active: () =>
            mounted &&
            identical(widget.state, owner) &&
            client != null &&
            owner.ownsConnection(generation, client),
      ),
      ..._errors,
      if (_runtimeReadOnlyReason case final reason?) Text(reason),
      if (snapshot != null && draft != null)
        OptionsRuntimeEditor(
          key: ObjectKey(draft),
          snapshot: snapshot,
          draft: draft,
          page: _page,
          saving: _runtimeBusy,
          onSave: _saveRuntime,
          onReset: () {
            final scope = _runtimeScope;
            if (scope != null &&
                identical(scope.draft, draft) &&
                identical(scope.snapshot, snapshot)) {
              agentRuntimeWrites.reset(scope);
            }
          },
        )
      else ...[
        const Text(
          'Service-wide host grants. A model choice does not grant access or approve actions.',
        ),
        for (final row in const [
          ('allow_write', 'File writes'),
          ('allow_shell', 'Shell commands'),
          ('network', 'Network access'),
          ('yolo', 'YOLO approval mode'),
        ])
          _field(
            row.$2,
            permissions is Map && permissions[row.$1] is bool
                ? permissions[row.$1] == true
                      ? 'Allowed by host policy'
                      : 'Not granted by this host flag'
                : 'Unavailable',
          ),
        const Text(
          'Service-wide execution controls are unavailable from this host. Existing approval and isolation checks remain in force.',
        ),
      ],
    ]);
  }

  Widget _runtimeSettings() {
    final snapshot = _runtime, draft = _runtimeDraft;
    final owner = widget.state, client = widget.state.client;
    final generation = owner.connectionGeneration;
    return _scroll([
      if (_page == OptionsPage.workspace)
        OptionsWorkspaceSettings(
          key: ObjectKey(client),
          api: client?.workspaceSettings,
          onChanged: () => unawaited(_refresh()),
          active: () =>
              mounted &&
              identical(widget.state, owner) &&
              client != null &&
              owner.ownsConnection(generation, client),
        ),
      ..._errors,
      if (_runtimeReadOnlyReason case final reason?) Text(reason),
      if (snapshot != null && draft != null)
        OptionsRuntimeEditor(
          key: ObjectKey(draft),
          snapshot: snapshot,
          draft: draft,
          page: _page,
          workspaceDirectoryOnly: _page == OptionsPage.workspace,
          saving: _runtimeBusy,
          onSave: _saveRuntime,
          onReset: () {
            final scope = _runtimeScope;
            if (scope != null) agentRuntimeWrites.reset(scope);
          },
        )
      else
        _unavailable(
          'Execution settings unavailable',
          'Connect to an updated Agent host with owner execution settings enabled.',
        ),
    ]);
  }

  Widget _capabilities() {
    final owner = widget.state, client = owner.client;
    final generation = owner.connectionGeneration;
    final section = _page == OptionsPage.tools
        ? 'tools'
        : _page == OptionsPage.skills
        ? 'skills'
        : 'plugins';
    return OptionsCapabilities(
      key: ValueKey('options-capabilities-$section'),
      api: client?.capabilities,
      section: section,
      active: () =>
          mounted &&
          identical(widget.state, owner) &&
          client != null &&
          owner.ownsConnection(generation, client),
    );
  }

  Widget _data() => _scroll([
    const Text(
      'The authoritative transcript is separate from optional Converse memory.',
    ),
    _field(
      'Session service',
      widget.state.connection?.sessionUrl ?? 'Not configured',
    ),
    _field(
      'Converse session',
      widget.state.converseSession?.sessionId ?? 'No selected session',
    ),
    _field(
      'Agent session',
      widget.state.agentSession?.sessionId ?? 'No selected session',
    ),
    const Text(
      'Transcript retention, bulk export and deletion are host-managed. Forgetting a memory note does not delete the transcript.',
    ),
  ]);
  Widget _tasks() => _scroll([
    const Text('Task execution bounds'),
    ..._errors,
    _field(
      'Maximum steps per task',
      _agent?['max_steps']?.toString() ?? 'Unavailable',
    ),
    const Text(
      'Changing a model affects new tasks. It does not restart, cancel or rewrite existing work.',
    ),
    for (final task in widget.state.tasks)
      DesignPanel(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            _field('Task', task.taskId),
            _field('State', task.state),
            _field(
              'Harness',
              task.harnessVersion ?? 'Historical identity unavailable',
            ),
          ],
        ),
      ),
  ]);
  Widget _resources() => _scroll([
    const Text('Resource policy and model residency are owned by the host.'),
    _field(
      'Converse',
      widget.state.converseOnline ? 'Service reachable' : 'Service unavailable',
    ),
    _field(
      'Agent',
      widget.state.agentOnline ? 'Service reachable' : 'Service unavailable',
    ),
    const Text(
      'A reachable service is not proof that a model is loaded or that GPU memory is available. Resource handoff controls remain in Agent.',
    ),
    SwitchListTile(
      contentPadding: EdgeInsets.zero,
      title: const Text('Intelligent UI'),
      subtitle: const Text(
        'Display structured tables, charts and interactive artifacts in the conversation.',
      ),
      value: widget.presentation.preferences.intelligentUi,
      onChanged: _savingPreference
          ? null
          : (value) => _preference(
              widget.presentation.preferences.copyWith(intelligentUi: value),
            ),
    ),
  ]);
}
