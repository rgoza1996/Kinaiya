/// The OpenRouter preset: one saved key, one picked model, no address to type.
library;

import 'converse_models.dart';
import 'provider_settings.dart';

const openRouterBaseUrl = 'https://openrouter.ai/api/v1';

/// Kept apart from other OpenRouter keys and profiles, such as speech output,
/// so replacing this key cannot disturb them.
const openRouterCredentialId = 'openrouter-chat';
final _slot = RegExp(r'^openrouter-chat(-[2-9])?$');

Never _bad() => throw const FormatException('Invalid OpenRouter model list');

/// "0.6" reads as money when written "0.60"; smaller prices keep every digit.
String _cents(String price) =>
    RegExp(r'^\d+\.\d$').hasMatch(price) ? '${price}0' : price;

class OpenRouterModel {
  OpenRouterModel.fromJson(Object? value) {
    if (value is! Map<String, Object?> || value.length != 8) _bad();
    final id = value['id'], name = value['name'];
    final context = value['context_tokens'],
        output = value['max_output_tokens'];
    final tools = value['tools'], reasoning = value['reasoning'];
    final input = value['input_price'], outputPrice = value['output_price'];
    if (id is! String ||
        id.isEmpty ||
        name is! String ||
        name.isEmpty ||
        (context != null && (context is! int || context < 1)) ||
        (output != null && (output is! int || output < 16)) ||
        tools is! bool ||
        !providerEfforts.contains(reasoning) ||
        (input != null && input is! String) ||
        (outputPrice != null && outputPrice is! String)) {
      _bad();
    }
    this.id = id;
    this.name = name;
    contextTokens = context as int?;
    maxOutputTokens = output as int?;
    this.tools = tools;
    this.reasoning = reasoning as String;
    inputPrice = input as String?;
    this.outputPrice = outputPrice as String?;
  }
  late final String id, name, reasoning;
  late final int? contextTokens, maxOutputTokens;
  late final bool tools;

  /// US dollars per million tokens. Null when no fixed price is stated.
  late final String? inputPrice, outputPrice;

  String get summary {
    final context = contextTokens;
    final free = inputPrice == '0' && outputPrice == '0';
    return [
      if (free)
        'Free'
      else if (inputPrice != null && outputPrice != null)
        '\$${_cents(inputPrice!)} in / \$${_cents(outputPrice!)} out per 1M tokens',
      if (context != null)
        context >= 1000000
            ? '${(context / 1000000).toStringAsFixed(1).replaceFirst('.0', '')}M context'
            : context >= 1000
            ? '${context ~/ 1000}K context'
            : '$context context',
      if (tools) 'Tools',
    ].join(' · ');
  }

  bool matches(String query) {
    final text = '$name $id'.toLowerCase();
    return query
        .toLowerCase()
        .split(RegExp(r'\s+'))
        .every((word) => text.contains(word));
  }
}

class OpenRouterModelList {
  OpenRouterModelList.fromJson(Object? value) {
    if (value is! Map<String, Object?> ||
        value['schema_version'] != '1.0' ||
        value['base_url'] != openRouterBaseUrl) {
      _bad();
    }
    final status = value['status'], models = value['models'];
    final truncated = value['truncated'];
    if (status is! String ||
        models is! List ||
        models.length > limit ||
        truncated is! bool) {
      _bad();
    }
    this.status = status;
    this.truncated = truncated;
    this.models = List.unmodifiable(models.map(OpenRouterModel.fromJson));
  }
  static const limit = 1000;
  late final String status;
  late final bool truncated;
  late final List<OpenRouterModel> models;

  bool get ok => status == 'ok';
  String? get problem => switch (status) {
    'ok' =>
      models.isEmpty
          ? 'Your OpenRouter account settings leave no chat model available.'
          : null,
    'key_rejected' =>
      'OpenRouter did not accept this key. Copy it again from openrouter.ai and paste it here.',
    'forbidden' =>
      'OpenRouter refused this key. Check the key’s permissions on openrouter.ai.',
    'rate_limited' => 'OpenRouter is busy. Try again in a moment.',
    'unreachable' => 'The Kinaiya host could not reach OpenRouter.',
    _ => 'OpenRouter did not return a usable model list. Try again.',
  };
}

/// Whether Converse currently uses a profile this preset wrote.
String? openRouterModelInUse(
  ProviderCatalogSnapshot catalog,
  ConverseModelSelection selection,
) {
  for (final profile in catalog.profiles) {
    if (profile.id == selection.catalog?.id &&
        _slot.hasMatch(profile.id) &&
        _ours(profile)) {
      return profile.model;
    }
  }
  return null;
}

bool _ours(ProviderProfile profile) =>
    profile.kind == 'compatible' &&
    profile.config['base_url'] == openRouterBaseUrl;

ConverseCatalogBinding _binding(
  String id,
  Object? generation,
  Object? digest,
) => ConverseCatalogBinding.fromJson({
  'id': id,
  'generation': generation,
  'configuration_sha256': digest,
});

/// How to make [model] selectable: an existing profile, or one to save.
class OpenRouterProfilePlan {
  OpenRouterProfilePlan._(this.id, this.label, this.config, this.existing);

  /// Saving a profile retires its previous version at once. The profile that
  /// Converse uses now is therefore never rewritten: if a later step fails,
  /// the current model keeps working.
  static OpenRouterProfilePlan? of(
    ProviderCatalogSnapshot catalog,
    ConverseModelSelection selection,
    ProviderCredentialBinding credential,
    OpenRouterModel model,
  ) {
    final reserve = model.maxOutputTokens;
    final config = providerConfig({
      'kind': 'compatible',
      'base_url': openRouterBaseUrl,
      'model': model.id,
      'allow_cloud': true,
      'credential': credential.toJson(),
      'max_tokens': reserve != null && reserve < 2048 ? reserve : 2048,
      'context_tokens': null,
      'reasoning_effort': model.reasoning,
      'timeout_s': 90,
    });
    final digest = providerConfigurationDigest(config);
    for (final profile in catalog.profiles) {
      if (_slot.hasMatch(profile.id) &&
          !profile.removed &&
          profile.credentialAvailable &&
          profile.configurationSha256 == digest) {
        return OpenRouterProfilePlan._(
          profile.id,
          profile.label,
          config,
          _binding(profile.id, profile.generation, digest),
        );
      }
    }
    for (var number = 1; number <= 9; number++) {
      final id = number == 1 ? 'openrouter-chat' : 'openrouter-chat-$number';
      if (id == selection.catalog?.id) continue;
      final used = catalog.profiles.where((profile) => profile.id == id);
      if (used.isEmpty
          ? catalog.profiles.length < 32
          : _ours(used.single) && used.single.generation < 64) {
        return OpenRouterProfilePlan._(id, model.name, config, null);
      }
    }
    return null;
  }

  final String id, label;
  final Map<String, Object?> config;
  final ConverseCatalogBinding? existing;

  Map<String, Object?> change(int revision, String key) => {
    'schema_version': '1.0',
    'expected_revision': revision,
    'idempotency_key': key,
    'operation': 'profile_upsert',
    'profile_id': id,
    'label': label,
    'config': config,
  };

  ConverseCatalogBinding saved(ProviderChangeReceipt receipt) =>
      _binding(id, receipt.generation, providerConfigurationDigest(config));
}
