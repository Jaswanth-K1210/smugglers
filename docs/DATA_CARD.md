# OpenSTS dataset card (draft for the Zenodo release)

**What:** Sentinel-1 VV tiles (1024 px, 10 m, UTM) with vessel / sts boxes; AIS-unmatched
vessel and STS candidate lists; GFW encounter ground truth (`results/sts_groundtruth.csv`);
the frozen YOLO26n weights. Licence CC BY-NC 4.0 (`DATA_LICENSE.md`), code AGPL-3.0.

**Regions and dates:** Skagen, Denmark (labels: DMA AIS, 2026 Jul-Aug; STS evaluation:
2025); Fujairah anchorage, Gulf of Oman and Gulf of Laconia, Greece (GFW AIS, 2026 Jul-Sep).

**Label method:** AIS interpolated to the acquisition second and boxed on the SAR target
(Doppler-aware search radius, length 0.5-2x AIS). Oman and Laconia: detections of the
Skagen model confirmed by a GFW AIS identity (pseudo-labels). See RESULTS §1, §6.

**Known label errors:** ships the Skagen model missed are unlabeled in Oman and Laconia;
rafted pairs merge into one blob at 10 m; the length filter drops ships with wrong AIS
dimensions.

**Intended use:** research on SAR ship detection and STS screening. AIS-unmatched means
no AIS identity matched; it is not evidence of concealment. No candidate is confirmed.

## Redistribution terms (checked 2026-12-02)

| Source | What we may release | Verified from |
|---|---|---|
| Copernicus Sentinel-1/2 | Tiles and derived products, with "Contains modified Copernicus Sentinel data [year]" | Copernicus free, full and open data policy |
| Global Fishing Watch API | Derived data, non-commercial only (CC BY-NC 4.0), with GFW attribution and a "Powered by Global Fishing Watch" link on visuals | globalfishingwatch.org/our-apis/documentation/docs/license-rate-limits |
| Danish Maritime Authority AIS | Attribution required ("Danish Maritime Authority"), data "as is", under the Danish public-data conditions. **Explicit redistribution of raw AIS not confirmed** | dma.dk "Conditions for the use of data" |

**Decision until DMA confirms:** release labels (boxes + MMSI + AIS length only), never the
raw DMA AIS files; anyone can re-download those free from DMA. Ask DMA (AIS data team) to
confirm before adding raw AIS.

**Not released:** `data/auth_secret`, `data/users.db` (app secrets and accounts),
`data/regional_ais` (provenance unverified), raw `ais_raw` / `sar_raw` (re-downloadable).

**Rebuild:** `src/fetch_s1.py` re-downloads each scene by its id from Planetary Computer;
`src/autolabel.py` rebuilds the Skagen labels from DMA AIS. Scene ids are in the label
file names. Checksums and version number: add at release (`shasum -a 256`).
