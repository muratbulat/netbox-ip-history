# English–Turkish terminology glossary

Reference terms for the Turkish catalog (`netbox_ip_history/locale/tr/LC_MESSAGES/django.po`). The
audience is experienced network and infrastructure administrators in Türkiye. The terms are contextual,
not blind global replacements. Adapt the wording to the meaning and to the space in the UI.

## Sources of terminology

1. **NetBox's own Turkish catalog** (`netbox/translations/tr/`) is the primary reference for NetBox
   objects: *Cihaz*, *Sanal makine*, *Arayüz*, *Kiracı*, *Önek*, *Küme*, *Konum*, *Site*,
   *Değişiklik günlüğü*.
2. **NetBox DNS Inventory**, for consistency across the plugins: *Deneme çalıştırması*, *Kaynak*,
   *Ayrıntılar*.
3. This glossary, for the plugin's own concepts.

## Plugin concepts

| English | Turkish | Notes |
|---|---|---|
| IP History (menu, product area) | IP Geçmişi | |
| Timeline | IP Geçmişi | The search and timeline page. *Zaman çizelgesi* is too literal. In the menu, the item repeats its group title (*IP Geçmişi › IP Geçmişi*). |
| Investigation | İnceleme | Menu group and the investigation card. |
| Source Comparison | Kaynak Karşılaştırması | |
| Event / Events (menu) | Kayıt / Değişiklik Kayıtları | An event is one recorded change or observation. The model is *IP geçmişi kaydı*. |
| Event (table column), Event type | Kayıt türü | The column shows the event type. The filter fieldset uses the context `filter fieldset` and is *Kayıt*. |
| Asset / Assets (menu) | Cihaz/VM / Cihazlar ve VM'ler | |
| Historical asset | Geçmiş cihaz/VM kaydı | |
| Owner | IP'nin atandığı cihaz/VM | Shortened to *Atandığı cihaz/VM* in columns and panels; *Cihaz/VM* inside sentences. Avoid *sahip*. |
| Current owner | Güncel cihaz/VM | |
| Historical owners | Geçmişte N cihaz/VM | |
| Candidate | Olası cihaz/VM | |
| Owner changed | IP ataması değişti | |
| Assignment | IP ataması | |
| Ownership period | IP kullanım dönemi | |
| Current ownership | Güncel IP ataması | |
| Release, released | Atamanın kaldırılması, ataması kaldırıldı | Not *serbest bırakma*. |
| No release recorded | IP atamasının kaldırıldığına dair kayıt yok | In the narrow period column: *kaldırılma kaydı yok*. |
| Recovery lookup | Geçmiş IP/cihaz sorgulama | |
| Import / Import jobs | İçe aktarma / İçe aktarma işlemleri | *Job* is *İşlem*. A NetBox background job is *arka plan görevi*. NetBox DNS Inventory still uses *İş*; align it when that catalog is next reviewed. |
| Rollback, roll back | Geri alma, geri al | |
| Dry run | Deneme çalıştırması | |
| Repair run, repair change | Geçmiş kayıt onarımı işlemi, geçmiş kayıt onarımı değişikliği | *Geçmiş onarım işlemi* would read as "a past repair". |
| before / after (values of a repair change) | önceki değer / sonraki değer | |
| After / Before (date filters) | Bu tarihten itibaren / Bu tarihten önce | *after* includes the time; *before* excludes it. |
| Data completeness | Geçmiş kayıt kapsamı | |
| Data gap | Kayıt eksikliği | |
| Undated | Tarih bilgisi yok | |
| Associated IP addresses | İlişkili IP adresleri | |
| Identity provenance | Kimlik bilgisinin kaynağı | |
| Placement | Yerleşim bilgisi | Site, location, cluster. |
| Duplicates | Yinelenen kayıtlar | |
| Created (import count) / Deleted (asset filter) | Oluşturulan / Silinmiş | The contexts `import record count` and `asset filter`. As event types they are *Oluşturuldu* / *Silindi*. |
| Search (field label) / Search (button) | Arama / Ara | The context `field label`. |
| Address prefix (search help, e.g. `192.0.2`) | Adresin baş kısmı | Not *önek*, which is NetBox's Prefix object. |
| Native (NetBox's own change tracking) | NetBox kaynaklı | |
| Native / Generic (Supported Formats page) | Özel / Genel | Here *native* means a format-specific parser, not NetBox. |
| Global (VRF) | Global | NetBox uses *Küresel*. The plugin keeps *Global* because users type this literal value in the VRF filter and in the `vrf:global` search operator. |

## Evidence and certainty

A translation must never claim more certainty than the history supports. Each level has its own label,
and the tests check that they stay distinct.

| English | Turkish | Meaning |
|---|---|---|
| Evidence | Kanıt | |
| Confidence | Güven düzeyi | |
| Identity confidence | Kimlik güven düzeyi | |
| Strong / Weak / Low | Güçlü / Zayıf / Düşük | Matched by object ID / by name only / little evidence. |
| Confirmed | Doğrulanmış | Recorded by the change log at the time of the change. |
| Confirmed (change log) | Kayıtla doğrulanmış | The badge in the name history. |
| Observed | Gözlemlenmiş | Seen in an inventory observation, so the time is the observation time. |
| Inferred | Çıkarıma dayalı | Derived from other records, not recorded directly. |
| Ambiguous | Belirsiz | Several candidates fit the evidence. |
| Uncertain | Doğrulanmamış | The name's evidence is unknown. |
| Unverified | Doğrulanmamış | |
| Unknown | Bilinmiyor | |
| at or before (this time) | en geç (bu zamanda) | Never just *bu zamanda*. |
| may have been | … olabilir | Keep the possibility. |
| Insufficient evidence | Yetersiz kanıt | |
| Unrecoverable | Kurtarılamaz | |

## Never translated

- **Product and vendor names:** NetBox, GestióIP, phpIPAM, Infoblox NIOS, vCenter, netbox-sync and others.
- **Abbreviations:** IP, IPv4, IPv6, VM, VRF, VLAN, DNS, UUID, MAC, CIDR, API, CSV, JSON, XML, RD,
  SHA-256, ISO 8601, IANA.
- **Search operators and field names:** `host:`, `vrf:`, `after:`, `before:`, `-word`, `field:value`.
  In help text, *alan:değer* and *-kelime* describe the syntax; the operators themselves stay in English.
- **API fields, identifiers, management commands and configuration parameters:** for example
  `import_ip_history --native` and `observation_interval`.

## Direction of an assignment

An IP address is assigned *to* a device or VM: *adresin atandığı cihaz/VM*, *cihaz/VM'ye atanmış adresler*.
Never *adrese atanmış cihaz*.

## Style

- **Capitalisation:** menu items and page titles use title case (*Değişiklik Kayıtları*). Column headers,
  badges, buttons, form labels and sentences use sentence case (*Güven düzeyi*).
- **Short labels:** use short forms for columns, badges and buttons, and full sentences for help text,
  warnings and errors.
- **Suffixes after abbreviations:** use an apostrophe, following the pronunciation: *IP'nin*, *VM'ler*,
  *VRF'ler*, *NetBox'ta*.
- **Spelling:** follow TDK (*söz dizimi*, *itibarıyla*, *hâlâ*).
- **Message contexts:** when one English string has two UI roles, use `pgettext_lazy(context, text)`
  in code and translate each context separately.
- **Placeholders and markup:** keep every placeholder (`%(name)s`, `{name}`, `{name!r}`), plural form and
  HTML tag. `tests/test_i18n.py` checks this for every entry.

## Updating the catalog

```sh
cd netbox_ip_history
python -m django makemessages -l tr            # from a NetBox environment with the plugin enabled
msgfmt -c -o locale/tr/LC_MESSAGES/django.mo locale/tr/LC_MESSAGES/django.po
```

Resolve every fuzzy entry before committing: Django ignores fuzzy translations at run time.
