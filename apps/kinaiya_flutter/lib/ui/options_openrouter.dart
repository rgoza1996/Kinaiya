import 'dart:async';

import 'package:flutter/material.dart';
import 'package:uuid/uuid.dart';

import '../api/converse_model_client.dart';
import '../api/converse_models.dart';
import '../api/openrouter_setup.dart';
import '../api/provider_client.dart';
import '../api/provider_settings.dart';
import 'design_tokens.dart';

/// OpenRouter in two steps: paste a key, pick a model. Everything else is
/// filled in. Nothing is read or sent until the owner opens the panel.
class OptionsOpenRouter extends StatefulWidget {
  const OptionsOpenRouter({
    super.key,
    required this.providers,
    required this.converse,
    required this.active,
    required this.currentModel,
    required this.cloudAllowed,
    required this.onOpenPrivacy,
    required this.onInvalidate,
    required this.onSettled,
  });
  final ProviderApi? providers;
  final ConverseModelsApi? converse;

  /// Binds this panel to the connection it was built for.
  final bool Function() active;

  /// The model Converse last reported, which another screen may have changed.
  final String? currentModel;

  /// The owner's privacy setting. This panel never changes it.
  final bool cloudAllowed;
  final VoidCallback onOpenPrivacy, onInvalidate;
  final Future<void> Function() onSettled;
  @override
  State<OptionsOpenRouter> createState() => _OptionsOpenRouterState();
}

/// A model change whose outcome is unknown. It outlives the panel, because the
/// shared client refuses every other model change until this one is settled.
class _Unsettled {
  _Unsettled(this.owner, this.before, this.body, this.model);
  final ConverseModelsApi owner;
  final ConverseModelsSnapshot before;
  final Map<String, Object?> body;
  final String model;
}

class _Stop implements Exception {
  const _Stop(this.message);
  final String message;
}

const _unconfirmed =
    'The host did not confirm the change. Check it before picking another model.';

class _OptionsOpenRouterState extends State<OptionsOpenRouter> {
  static final _unsettled = <_Unsettled>[];
  final _key = TextEditingController(), _search = TextEditingController();
  ProviderCredentialBinding? _credential;
  OpenRouterModelList? _models;
  String? _picked, _problem, _saving;
  bool _working = false, _opened = false, _editingKey = false;

  String? get _inUse =>
      widget.currentModel == null || widget.currentModel == _picked
      ? _picked
      : null;
  bool get _live => mounted && widget.active();
  _Unsettled? get _pending {
    final converse = widget.converse;
    if (converse == null) return null;
    return _unsettled
        .where((item) => converse.sameOwner(item.owner))
        .firstOrNull;
  }

  @override
  void dispose() {
    _key.clear();
    _key.dispose();
    _search.dispose();
    super.dispose();
  }

  /// Runs one owner action at a time and turns every failure into a sentence.
  Future<void> _run(Future<void> Function() action) async {
    if (_working || !_live) return;
    setState(() {
      _working = true;
      _problem = null;
    });
    String? problem;
    try {
      await action();
    } on _Stop catch (stop) {
      problem = stop.message;
    } on ProviderFailure catch (failure) {
      problem = failure.status == 409
          ? 'Provider settings changed elsewhere. Try again.'
          : 'The Kinaiya host did not complete the request. Try again.';
    } on ConverseModelFailure {
      problem = 'The Converse service did not complete the request. Try again.';
    } on FormatException {
      problem =
          'The host sent settings this app does not understand. Update Kinaiya on the host.';
    }
    if (mounted) {
      setState(() {
        _working = false;
        _saving = null;
        if (widget.active()) _problem = problem;
      });
    }
  }

  void _check() {
    if (!_live) throw const _Stop('The connection changed. Try again.');
  }

  Future<void> _open() => _run(() async {
    final providers = widget.providers!, converse = widget.converse!;
    final catalog = await providers.inspect();
    final selection = (await converse.inspect()).selection;
    _check();
    final saved = catalog.credentials
        .where((item) => item.id == openRouterCredentialId && item.available)
        .firstOrNull;
    setState(() {
      _credential = saved?.binding;
      _picked = openRouterModelInUse(catalog, selection);
    });
    if (saved != null) await _list();
  });

  Future<void> _list() async {
    final list = await widget.providers!.openRouterModels(_credential!);
    _check();
    setState(() {
      _models = list;
      _editingKey = list.status == 'key_rejected';
    });
    if (list.problem case final problem?) throw _Stop(problem);
  }

  Future<void> _connect() => _run(() async {
    final key = _key.text.trim();
    if (key.isEmpty || RegExp(r'[^\x21-\x7e]').hasMatch(key)) {
      throw const _Stop('Paste the whole key from openrouter.ai, on one line.');
    }
    final providers = widget.providers!;
    final revision = (await providers.inspect()).revision;
    _check();
    final body = <String, Object?>{
      'schema_version': '1.0',
      'expected_revision': revision,
      'idempotency_key': const Uuid().v4(),
      'operation': 'credential_import',
      'credential_id': openRouterCredentialId,
      'key': key,
    };
    _key.clear();
    try {
      final receipt = await providers.change(body);
      _check();
      setState(() {
        _credential = ProviderCredentialBinding(
          receipt.id,
          receipt.generation as String,
        );
        _models = null;
        _editingKey = false;
      });
    } on ProviderFailure catch (failure) {
      if (!failure.unconfirmed) rethrow;
      // A receipt cannot prove which key was stored, so it settles nothing.
      throw const _Stop('The host did not confirm the key. Paste it again.');
    } finally {
      body.clear();
    }
    final previous = _picked;
    await _list();
    // The model in use was tied to the replaced key, so move it to the new one.
    final model = _models!.models
        .where((item) => item.id == previous)
        .firstOrNull;
    if (model != null) await _use(model);
  });

  /// One lookup of the exact receipt settles a lost reply; it never saves again.
  Future<ProviderChangeReceipt> _saved(
    ProviderApi providers,
    Map<String, Object?> body,
  ) async {
    try {
      return await providers.change(body);
    } on ProviderFailure catch (failure) {
      if (!failure.unconfirmed) rethrow;
      final receipt = await providers.receipt(
        body['idempotency_key'] as String,
      );
      if (!receipt.matches(body)) throw const FormatException();
      return receipt;
    }
  }

  Future<void> _use(OpenRouterModel model) async {
    final providers = widget.providers!, converse = widget.converse!;
    if (converse.hasUnconfirmedChange) {
      throw const _Stop(
        'An earlier model change is still unconfirmed. Settle it first, under Converse text model.',
      );
    }
    setState(() => _saving = model.id);
    final before = await converse.inspect();
    _check();
    if (before.busy) {
      throw const _Stop(
        'Kinaiya is still replying. Pick the model again when it finishes.',
      );
    }
    final catalog = await providers.inspect();
    _check();
    final plan = OpenRouterProfilePlan.of(
      catalog,
      before.selection,
      _credential!,
      model,
    );
    if (plan == null) {
      throw const _Stop(
        'There is no room for another provider profile. Remove one under Providers.',
      );
    }
    final binding =
        plan.existing ??
        plan.saved(
          await _saved(
            providers,
            plan.change(catalog.revision, const Uuid().v4()),
          ),
        );
    _check();
    final now = await converse.inspect();
    _check();
    final choice = ConverseModelSelection.catalog(binding, null);
    if (!now.selection.matches(choice)) {
      if (now.busy || !now.permits(choice)) {
        throw const _Stop(
          'The model is saved but not in use yet. Pick it again in a moment.',
        );
      }
      final item = _Unsettled(
        converse,
        now,
        now.change(choice, const Uuid().v4()),
        model.id,
      );
      _unsettled.add(item);
      widget.onInvalidate();
      try {
        await converse.change(item.body);
        _unsettled.remove(item);
      } on ConverseModelFailure catch (failure) {
        if (!failure.dispatched) {
          _unsettled.remove(item);
          rethrow;
        }
        await _settle(item, converse, resend: false);
      } finally {
        await widget.onSettled();
      }
    }
    if (_live) setState(() => _picked = model.id);
  }

  /// Look for the receipt; only the owner's own tap may send the same change
  /// again, and only a newer revision proves that it can no longer apply.
  Future<void> _settle(
    _Unsettled item,
    ConverseModelsApi converse, {
    required bool resend,
  }) async {
    try {
      final receipt = await converse.receipt(
        item.body['idempotency_key'] as String,
      );
      if (!receipt.matches(item.body)) throw const _Stop(_unconfirmed);
      _unsettled.remove(item);
      return;
    } on ConverseModelFailure catch (failure) {
      if (!resend || failure.status != 404) throw const _Stop(_unconfirmed);
    }
    _check();
    try {
      await converse.change(item.body);
      _unsettled.remove(item);
      return;
    } on ConverseModelFailure {
      final fresh = await converse.inspect();
      try {
        converse.releaseFenced(item.body, item.before.instanceId, fresh);
      } on ConverseModelFailure {
        throw const _Stop(_unconfirmed);
      }
      _unsettled.remove(item);
      throw const _Stop('That change was not applied. Pick the model again.');
    }
  }

  Future<void> _resume(_Unsettled item) => _run(() async {
    widget.onInvalidate();
    try {
      await _settle(item, widget.converse!, resend: true);
      if (_live) setState(() => _picked = item.model);
    } finally {
      await widget.onSettled();
    }
  });

  Widget _keyForm() => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      TextField(
        key: const ValueKey('openrouter-key'),
        controller: _key,
        enabled: !_working,
        obscureText: true,
        autocorrect: false,
        enableSuggestions: false,
        decoration: const InputDecoration(
          labelText: 'OpenRouter API key',
          helperText:
              'Create one at openrouter.ai/keys. It is saved on your Kinaiya host.',
          helperMaxLines: 2,
          border: OutlineInputBorder(),
        ),
        onSubmitted: (_) => unawaited(_connect()),
      ),
      const SizedBox(height: KinaiyaDesign.spaceSm),
      Wrap(
        spacing: KinaiyaDesign.spaceSm,
        children: [
          FilledButton(
            key: const ValueKey('openrouter-connect'),
            onPressed: _working ? null : () => unawaited(_connect()),
            child: const Text('Save key and show models'),
          ),
          if (_credential != null)
            TextButton(
              onPressed: _working
                  ? null
                  : () => setState(() {
                      _key.clear();
                      _editingKey = false;
                    }),
              child: const Text('Cancel'),
            ),
        ],
      ),
    ],
  );

  Widget _picker(OpenRouterModelList list) {
    final query = _search.text.trim();
    final shown = [
      for (final model in list.models)
        if (query.isEmpty || model.matches(query)) model,
    ];
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        TextField(
          key: const ValueKey('openrouter-search'),
          controller: _search,
          onChanged: (_) => setState(() {}),
          decoration: InputDecoration(
            prefixIcon: const Icon(Icons.search),
            labelText: 'Search ${list.models.length} models',
          ),
        ),
        SizedBox(
          height: 320,
          child: shown.isEmpty
              ? const Center(child: Text('No models match your search.'))
              : ListView.builder(
                  key: const ValueKey('openrouter-models'),
                  primary: false,
                  itemCount: shown.length,
                  itemBuilder: (context, index) {
                    final model = shown[index], used = model.id == _inUse;
                    return ListTile(
                      key: ValueKey(('openrouter-model', model.id)),
                      dense: true,
                      contentPadding: EdgeInsets.zero,
                      selected: used,
                      enabled: !_working && _pending == null,
                      title: Text(model.name),
                      subtitle: Text(model.summary),
                      trailing: used
                          ? const Icon(Icons.check, semanticLabel: 'In use')
                          : null,
                      onTap: used
                          ? null
                          : () => unawaited(_run(() => _use(model))),
                    );
                  },
                ),
        ),
        if (list.truncated)
          const Text(
            'This list is shortened. Add any other model under Providers.',
          ),
      ],
    );
  }

  Widget _privacy() => Column(
    crossAxisAlignment: CrossAxisAlignment.start,
    children: [
      const Text(
        'OpenRouter runs in the cloud, but your privacy setting is Local inference only, so Kinaiya will not send it your messages. To chat with it, allow cloud use.',
        key: ValueKey('openrouter-privacy'),
      ),
      TextButton(
        onPressed: widget.onOpenPrivacy,
        child: const Text('Open privacy setting'),
      ),
    ],
  );

  @override
  Widget build(BuildContext context) {
    final pending = _pending, models = _models;
    final connected =
        widget.providers != null && widget.converse != null && widget.active();
    return DesignPanel(
      child: Material(
        type: MaterialType.transparency,
        child: ExpansionTile(
          key: const ValueKey('openrouter-panel'),
          tilePadding: EdgeInsets.zero,
          shape: const Border(),
          expandedCrossAxisAlignment: CrossAxisAlignment.stretch,
          title: const Text('OpenRouter'),
          subtitle: Text(
            _inUse == null
                ? 'Paste an API key, then pick a model for Converse.'
                : 'Converse uses $_inUse',
          ),
          onExpansionChanged: (open) {
            if (!open || _opened || !connected) return;
            _opened = true;
            unawaited(_open());
          },
          children: [
            if (!connected)
              const Text('Connect to your Kinaiya host to set up OpenRouter.')
            else ...[
              if (!widget.cloudAllowed) _privacy(),
              if (pending != null) ...[
                const Text(_unconfirmed),
                TextButton(
                  onPressed: _working
                      ? null
                      : () => unawaited(_resume(pending)),
                  child: const Text('Check the change'),
                ),
              ],
              if (_problem case final problem? when pending == null)
                Padding(
                  padding: const EdgeInsets.only(bottom: KinaiyaDesign.spaceSm),
                  child: Text(
                    problem,
                    key: const ValueKey('openrouter-problem'),
                    style: TextStyle(
                      color: Theme.of(context).colorScheme.error,
                    ),
                  ),
                ),
              if (_working) ...[
                const LinearProgressIndicator(),
                if (_saving != null) Text('Switching to $_saving…'),
              ],
              if (_credential == null && _working)
                const SizedBox.shrink()
              else if (_credential == null || _editingKey)
                _keyForm()
              else ...[
                if (models != null && models.models.isNotEmpty) _picker(models),
                Wrap(
                  spacing: KinaiyaDesign.spaceSm,
                  children: [
                    TextButton(
                      onPressed: _working
                          ? null
                          : () => setState(() => _editingKey = true),
                      child: const Text('Replace key'),
                    ),
                    TextButton(
                      onPressed: _working ? null : () => unawaited(_open()),
                      child: const Text('Refresh models'),
                    ),
                  ],
                ),
              ],
            ],
          ],
        ),
      ),
    );
  }
}
