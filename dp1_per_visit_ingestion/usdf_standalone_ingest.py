#!/usr/bin/env python
"""
Standalone DP1 per-visit ingestion for TXPipe, to be run at the USDF.

Purpose
-------
TXPipe's existing focal-plane diagnostics assume a star catalog that
already contains focal plane coordinates, and DP1 provides no
per-visit positions for coadd objects at all. This script builds the
two data products needed to study shape/PSF systematics as a function
of *where and when* each measurement was made - focal plane position,
altitude/azimuth, and ra/dec - from the DP1 butler repository. It is
deliberately standalone: it does not import TXPipe or ceci, and needs
only the LSST Science Pipelines environment (numpy, h5py, astropy and
the stack itself). It mirrors the logic of the TXPipe stages
TXIngestDP1VisitStars and TXIngestDP1DuplicatedObjects and writes
identical file formats, so the outputs can be downloaded and used
directly as the visit_star_catalog and duplicated_object_catalog
inputs to a local TXPipe run (e.g. examples/dp1/visit_plots.yml).

Output 1: visit_star_catalog.hdf5 (HDF5 group "stars")
------------------------------------------------------
One row per *star observation* in the DP1 single-visit "source"
catalogs, i.e. a star observed in N visits contributes N rows.

Star selection (--star-selection): by default the stars actually used
in that visit's PSF fit (calib_psf_used); alternatives are the
reserved validation stars (psf_reserved, not used in the fit and so
unbiased for residual tests), all point sources (extendedness == 0),
or everything. Rows with sky-source, centroid-failure, saturated or
interpolated centers, low PSF S/N (--min-snr) or invalid moments are
always dropped.

Per row it stores the position in four coordinate systems:
  x, y            detector pixel coordinates (from the source table)
  fov_x, fov_y    focal plane position in mm, from the ComCam camera
                  geometry (PIXELS -> FOCAL_PLANE transform)
  alt, az         horizon coordinates in degrees, computed with
                  astropy from (ra, dec) and the visit mid-exposure
                  time (TAI MJD) at the Rubin site; atmospheric
                  refraction is not included
  ra, dec         sky coordinates in degrees
plus the shape information:
  measured_e1/e2  star ellipticity from the second moments ixx/iyy/ixy
                  (the DP1 source table has no HSM e1/e2 values, only
                  moments, so e = (Q11-Q22, 2Q12)/(T + 2 sqrt(det Q)))
  model_e1/e2     the same quantity for the PSF model moments at the
                  star position (ixxPSF etc.), so measured - model is
                  the PSF model residual
  measured_T,     trace sizes ixx + iyy for star and PSF model
  model_T
and bookkeeping: sourceId, visit, detector, band, snr, mjd.

Output 2: duplicated_object_catalog.hdf5 (HDF5 group "objects")
---------------------------------------------------------------
One row per (object, visit) pair: every coadd object is duplicated
over all the single visits it was observed in, so that quantities
measured once on the coadd can be tested against per-visit coordinates.

The visit list for each object comes from the DP1 forced source
catalog, which is the only object <-> visit link in DP1 (the
single-visit source catalogs are not matched to objects). The forced
source catalog has no shape measurements of its own, so the shear is
taken from the coadd object table: g1, g2 and shear_sigma are the
{band}_hsmShapeRegauss_* columns (--shear-band, default i), and repeat
identically on every row of the same object. Only objects with a
valid HSM measurement are kept, and by default only extended objects
(galaxies; --include-stars keeps point sources too). No S/N or
ellipticity-outlier cuts are applied - noisy HSM measurements with
|e| >> 1 are left in, so apply e.g. |g| < 2 or a shear_sigma cut
downstream.

The per-visit coordinates are computed by pushing the object's coadd
position (coord_ra, coord_dec, identical on all its rows) through
each visit's per-detector WCS from the visit_summary dataset to get
pixel coordinates, then through the camera geometry to get the focal
plane position; alt/az come from astropy as above. Columns:
objectId, g1, g2, shear_sigma, ra, dec, visit, detector, band, tract,
patch, psfFlux, psfFluxErr, psfFlux_flag, x, y, fov_x, fov_y, alt,
az, mjd.

Region selection (both outputs)
-------------------------------
--field selects one of the seven DP1 fields, the three wide-fast-deep
"cosmology" fields (default), or all of DP1; --tracts overrides it
with explicit tract IDs. Objects are selected by the tract they lie
in. Visits for the star catalog are selected by the tract their
*boresight* lands in, so a single tract picks up fewer visits than
its whole field; the duplicated-object catalog instead includes every
visit that any selected forced source was measured on.

Usage at the USDF (SLAC S3DF)
-----------------------------
    source /sdf/group/rubin/sw/w_latest/loadLSST.sh
    setup lsst_distrib
    python usdf_standalone_ingest.py --output-dir /sdf/data/rubin/user/$USER/txpipe_dp1

Recommended first runs, to check everything on a small amount of data
before the full pass (a single good tract, or a few visits/patches):

    python usdf_standalone_ingest.py --output-dir . --tracts 2394
    python usdf_standalone_ingest.py --output-dir . --field EDFS --max-visits 5 --max-chunks 5

The outputs are gzip-compressed HDF5 and safe to rsync/scp while the
script is *not* running. Run inside tmux/screen or a batch job for
the full pass; the duplicated-object half is the slow part (it reads
~270M forced source rows and one visit_summary per visit).
"""
import argparse
import os

import h5py
import numpy as np

# Tract lists from RTN-095 table 2. These are duplicated from
# txpipe/ingest/dp1.py so that this script has no TXPipe dependency.
DP1_TRACTS = {
    # Euclid Deep Field South
    "EDFS": [2393, 2234, 2235, 2394],
    # Extended Chandra Deep Field South
    "ECDFS": [5062, 5063, 5064, 4848, 4849],
    # Low Galactic Latitude Field / Rubin_SV_095_-25
    "LGLF": [5305, 5306, 5525, 5526],
    # Fornax Dwarf Spheroidal Galaxy
    "FDSG": [4016, 4217, 4218, 4017],
    # Low Ecliptic Latitude Field / Rubin_SV_38_7
    "LELF": [10464, 10221, 10222, 10704, 10705, 10463],
    # Seagull Nebula
    "Seagull": [7850, 7849, 7610, 7611],
    # 47 Tuc Globular Cluster
    "47Tuc": [531, 532, 453, 454],
}
DP1_COSMOLOGY_FIELDS = ["EDFS", "ECDFS", "LGLF"]
DP1_COSMOLOGY_TRACTS = sum([DP1_TRACTS[f] for f in DP1_COSMOLOGY_FIELDS], [])
ALL_TRACTS = sum(DP1_TRACTS.values(), [])

# Location of the Simonyi Survey Telescope on Cerro Pachón, from RTN-095
RUBIN_SITE_LATITUDE = -30.244639
RUBIN_SITE_LONGITUDE = -70.749417
RUBIN_SITE_HEIGHT = 2663.0

SOURCE_COLUMNS = [
    "sourceId",
    "visit",
    "detector",
    "band",
    "ra",
    "dec",
    "x",
    "y",
    "ixx",
    "iyy",
    "ixy",
    "ixxPSF",
    "iyyPSF",
    "ixyPSF",
    "psfFlux",
    "psfFluxErr",
    "extendedness",
    "calib_psf_used",
    "calib_psf_reserved",
    "sky_source",
    "centroid_flag",
    "pixelFlags_saturatedCenter",
    "pixelFlags_interpolatedCenter",
]

FORCED_COLUMNS = [
    "objectId",
    "coord_ra",
    "coord_dec",
    "visit",
    "detector",
    "band",
    "tract",
    "patch",
    "psfFlux",
    "psfFluxErr",
    "psfFlux_flag",
]


def moments_to_shear(ixx, iyy, ixy):
    # Same convention as txpipe.utils.conversion.moments_to_shear
    b = ixx + iyy + 2 * np.sqrt(ixx * iyy - ixy**2)
    e1 = (ixx - iyy) / b
    e2 = 2 * ixy / b
    return e1, e2


def radec_to_altaz(ra, dec, mjd_tai):
    import astropy.units as u
    from astropy.coordinates import AltAz, EarthLocation, SkyCoord
    from astropy.time import Time

    location = EarthLocation(
        lat=RUBIN_SITE_LATITUDE * u.deg,
        lon=RUBIN_SITE_LONGITUDE * u.deg,
        height=RUBIN_SITE_HEIGHT * u.m,
    )
    time = Time(mjd_tai, format="mjd", scale="tai")
    coord = SkyCoord(ra=ra * u.deg, dec=dec * u.deg)
    altaz = coord.transform_to(AltAz(obstime=time, location=location))
    return altaz.alt.deg, altaz.az.deg


def get_focal_plane_transforms():
    from lsst.obs.lsst import LsstComCam
    from lsst.afw.cameraGeom import PIXELS, FOCAL_PLANE

    camera = LsstComCam.getCamera()
    return {det.getId(): det.getTransform(PIXELS, FOCAL_PLANE) for det in camera}


def apply_transform_xy(transform, x, y):
    """
    Apply an afw geometry transform to arrays of x, y coordinates.

    Depending on the stack version, Transform.applyForward may not
    accept numpy arrays directly, but the underlying AST mapping
    always does; failing both, fall back to a list of Point2D.
    """
    xy = np.vstack([np.asarray(x, dtype=float), np.asarray(y, dtype=float)])
    try:
        if hasattr(transform, "getMapping"):
            out = transform.getMapping().applyForward(xy)
        else:
            out = transform.applyForward(xy)
        return np.asarray(out[0]), np.asarray(out[1])
    except TypeError:
        from lsst.geom import Point2D

        points = transform.applyForward([Point2D(float(a), float(b)) for a, b in zip(xy[0], xy[1])])
        return np.array([p.getX() for p in points]), np.array([p.getY() for p in points])


def pixels_to_focal_plane(transforms, detector, x, y):
    fov_x = np.full(x.size, np.nan)
    fov_y = np.full(x.size, np.nan)
    for det in np.unique(detector):
        sel = detector == det
        fov_x[sel], fov_y[sel] = apply_transform_xy(transforms[det], x[sel], y[sel])
    return fov_x, fov_y


def sanitize(data):
    if np.ma.isMaskedArray(data):
        data = data.filled(np.nan)
    data = np.asarray(data)
    if data.dtype.kind == "U":
        data = data.astype("S")
    elif data.dtype.kind == "M":
        data = data.astype(int)
    return data


class CatalogWriter:
    """
    Incrementally write a dict-of-columns catalog to an HDF5 group,
    using resizable compressed datasets so the total size does not
    need to be known in advance.
    """

    def __init__(self, path, group_name):
        self.path = path
        self.file = h5py.File(path, "w")
        self.group = self.file.create_group(group_name)
        self.size = 0

    def append(self, data):
        cols = {name: sanitize(col) for name, col in data.items()}
        n_new = len(next(iter(cols.values())))
        for name, col in cols.items():
            if name not in self.group:
                self.group.create_dataset(
                    name,
                    shape=(0,),
                    maxshape=(None,),
                    dtype=col.dtype,
                    chunks=True,
                    compression="gzip",
                    shuffle=True,
                )
            d = self.group[name]
            d.resize((self.size + n_new,))
            d[self.size :] = col
        self.size += n_new

    def close(self):
        self.file.close()


def choose_tracts(field):
    if field == "cosmology":
        return DP1_COSMOLOGY_TRACTS
    elif field == "all":
        return ALL_TRACTS
    else:
        return DP1_TRACTS[field]


def get_visit_info(butler, tracts):
    """
    Return {visit: TAI MJD of the exposure midpoint}, optionally
    restricted to visits whose boresight falls in the given tracts.
    """
    visit_table = butler.get("visit_table")
    if tracts is not None:
        skymap = butler.get("skyMap")
        tract = skymap.findTractIdArray(visit_table["ra"], visit_table["dec"], degrees=True)
        visit_table = visit_table[np.isin(tract, tracts)]

    visit_col = "visit" if "visit" in visit_table.columns else "visitId"
    return dict(zip(visit_table[visit_col], visit_table["expMidptMJD"]))


def select_stars(d, star_selection, min_snr):
    """
    Boolean mask of usable star observations in one visit's source
    table: the requested star sample, minus sky sources, centroid
    failures, saturated/interpolated centers, low S/N, and rows with
    invalid star or PSF moments.
    """
    if star_selection == "psf_used":
        cut = np.asarray(d["calib_psf_used"], dtype=bool)
    elif star_selection == "psf_reserved":
        cut = np.asarray(d["calib_psf_reserved"], dtype=bool)
    elif star_selection == "point_source":
        cut = np.asarray(d["extendedness"]) == 0
    elif star_selection == "all":
        cut = np.ones(len(d), dtype=bool)
    else:
        raise ValueError(f"Unknown star selection {star_selection}")

    cut &= ~np.asarray(d["sky_source"], dtype=bool)
    cut &= ~np.asarray(d["centroid_flag"], dtype=bool)
    cut &= ~np.asarray(d["pixelFlags_saturatedCenter"], dtype=bool)
    cut &= ~np.asarray(d["pixelFlags_interpolatedCenter"], dtype=bool)

    with np.errstate(invalid="ignore", divide="ignore"):
        snr = np.asarray(d["psfFlux"]) / np.asarray(d["psfFluxErr"])
    cut &= snr > min_snr

    for col in ["ixx", "iyy", "ixy", "ixxPSF", "iyyPSF", "ixyPSF"]:
        cut &= np.isfinite(np.asarray(d[col], dtype=float))

    return cut


def process_sources(d, transforms, mjd, star_selection, min_snr):
    """
    Turn one visit's source table into the output star columns:
    select stars, convert moments to ellipticities (star and PSF
    model), and attach the focal plane and alt/az positions.
    """
    cut = select_stars(d, star_selection, min_snr)

    cols = ["sourceId", "visit", "detector", "band", "ra", "dec", "x", "y"]
    output = {col: np.asarray(d[col])[cut] for col in cols}

    ixx = np.asarray(d["ixx"], dtype=float)[cut]
    iyy = np.asarray(d["iyy"], dtype=float)[cut]
    ixy = np.asarray(d["ixy"], dtype=float)[cut]
    ixx_psf = np.asarray(d["ixxPSF"], dtype=float)[cut]
    iyy_psf = np.asarray(d["iyyPSF"], dtype=float)[cut]
    ixy_psf = np.asarray(d["ixyPSF"], dtype=float)[cut]

    e1, e2 = moments_to_shear(ixx, iyy, ixy)
    psf_e1, psf_e2 = moments_to_shear(ixx_psf, iyy_psf, ixy_psf)
    output["measured_e1"] = e1
    output["measured_e2"] = e2
    output["model_e1"] = psf_e1
    output["model_e2"] = psf_e2
    output["measured_T"] = ixx + iyy
    output["model_T"] = ixx_psf + iyy_psf

    with np.errstate(invalid="ignore", divide="ignore"):
        output["snr"] = np.asarray(d["psfFlux"], dtype=float)[cut] / np.asarray(d["psfFluxErr"], dtype=float)[cut]

    output["fov_x"], output["fov_y"] = pixels_to_focal_plane(
        transforms,
        output["detector"],
        np.asarray(output["x"], dtype=float),
        np.asarray(output["y"], dtype=float),
    )

    output["alt"], output["az"] = radec_to_altaz(output["ra"], output["dec"], mjd)
    output["mjd"] = np.full(e1.size, mjd)

    return output


def ingest_visit_stars(butler, tracts, args):
    """
    Build visit_star_catalog.hdf5: loop over the single-visit source
    catalogs of every selected visit and write one row per selected
    star observation. See the module docstring for the column list.
    """
    path = os.path.join(args.output_dir, "visit_star_catalog.hdf5")
    print(f"Making {path}")

    transforms = get_focal_plane_transforms()
    visit_mjd = get_visit_info(butler, tracts)
    print(f"{len(visit_mjd)} visits have their boresight in the selected tracts")

    writer = CatalogWriter(path, "stars")
    refs = butler.query_datasets("source")
    n_chunks = len(refs)
    n_done = 0
    for i, ref in enumerate(refs):
        visit = ref.dataId["visit"]
        if visit not in visit_mjd:
            continue
        if args.max_visits and n_done >= args.max_visits:
            print(f"Stopping after {args.max_visits} visits as requested")
            break
        n_done += 1

        d = butler.get("source", dataId=ref.dataId, parameters={"columns": SOURCE_COLUMNS})
        data = process_sources(d, transforms, visit_mjd[visit], args.star_selection, args.min_snr)
        if len(data["ra"]) == 0:
            continue
        writer.append(data)
        print(f"Visit {visit} ({i + 1}/{n_chunks}): {len(data['ra']):,} stars, {writer.size:,} total")

    print(f"Wrote {writer.size:,} star observations to {path}")
    writer.close()


def load_object_shears(butler, tracts, band, extended_only=True):
    """
    Load the coadd HSM regauss shear of every object in the selected
    tracts with a valid measurement in the chosen band, sorted by
    objectId so the forced sources can be matched with searchsorted.
    Returns (objectId, g1, g2, shear_sigma) arrays.
    """
    columns = [
        "objectId",
        "refExtendedness",
        f"{band}_hsmShapeRegauss_e1",
        f"{band}_hsmShapeRegauss_e2",
        f"{band}_hsmShapeRegauss_sigma",
        f"{band}_hsmShapeRegauss_flag",
    ]

    ids, g1, g2, sigma = [], [], [], []
    for ref in butler.query_datasets("object"):
        if ref.dataId["tract"] not in tracts:
            continue
        d = butler.get("object", dataId=ref.dataId, parameters={"columns": columns})

        e1 = np.asarray(d[f"{band}_hsmShapeRegauss_e1"], dtype=float)
        e2 = np.asarray(d[f"{band}_hsmShapeRegauss_e2"], dtype=float)
        cut = ~np.asarray(d[f"{band}_hsmShapeRegauss_flag"], dtype=bool)
        cut &= np.isfinite(e1) & np.isfinite(e2)
        if extended_only:
            cut &= np.asarray(d["refExtendedness"]) == 1

        ids.append(np.asarray(d["objectId"])[cut])
        g1.append(e1[cut])
        g2.append(e2[cut])
        sigma.append(np.asarray(d[f"{band}_hsmShapeRegauss_sigma"], dtype=float)[cut])

    ids = np.concatenate(ids)
    g1 = np.concatenate(g1)
    g2 = np.concatenate(g2)
    sigma = np.concatenate(sigma)
    order = np.argsort(ids)
    return ids[order], g1[order], g2[order], sigma[order]


def process_forced_sources(d, transforms, visit_mjd, wcs_getter, obj_ids, obj_g1, obj_g2, obj_sigma):
    """
    Turn one patch's forced source table into output rows: match each
    row's objectId against the coadd shear table (dropping objects
    with no valid shear, and visits missing from the visit table),
    attach the repeated coadd shear, and compute the per-visit pixel,
    focal plane, and alt/az coordinates via each visit's WCS.
    """
    ids = np.asarray(d["objectId"])
    idx = np.clip(np.searchsorted(obj_ids, ids), 0, obj_ids.size - 1)
    match = obj_ids[idx] == ids
    match &= np.isin(np.asarray(d["visit"]), list(visit_mjd))

    idx = idx[match]
    output = {
        "objectId": ids[match],
        "g1": obj_g1[idx],
        "g2": obj_g2[idx],
        "shear_sigma": obj_sigma[idx],
        "ra": np.asarray(d["coord_ra"], dtype=float)[match],
        "dec": np.asarray(d["coord_dec"], dtype=float)[match],
    }
    for col in ["visit", "detector", "band", "tract", "patch", "psfFlux", "psfFluxErr", "psfFlux_flag"]:
        output[col] = np.asarray(d[col])[match]

    n = output["ra"].size
    for col in ["x", "y", "fov_x", "fov_y", "alt", "az", "mjd"]:
        output[col] = np.full(n, np.nan)

    for visit in np.unique(output["visit"]):
        in_visit = output["visit"] == visit
        output["mjd"][in_visit] = visit_mjd[visit]
        output["alt"][in_visit], output["az"][in_visit] = radec_to_altaz(
            output["ra"][in_visit], output["dec"][in_visit], visit_mjd[visit]
        )

        wcs_per_detector = wcs_getter(visit)
        for detector in np.unique(output["detector"][in_visit]):
            sel = in_visit & (output["detector"] == detector)
            wcs = wcs_per_detector.get(int(detector))
            if wcs is None:
                continue
            x, y = wcs.skyToPixelArray(output["ra"][sel], output["dec"][sel], degrees=True)
            output["x"][sel] = x
            output["y"][sel] = y
            output["fov_x"][sel], output["fov_y"][sel] = apply_transform_xy(transforms[int(detector)], x, y)

    return output


def ingest_duplicated_objects(butler, tracts, args):
    """
    Build duplicated_object_catalog.hdf5: load the coadd shears once,
    then loop over the forced source catalog patch by patch, writing
    one row per (object, visit) observation. See the module docstring
    for the column list.
    """
    path = os.path.join(args.output_dir, "duplicated_object_catalog.hdf5")
    print(f"Making {path}")

    transforms = get_focal_plane_transforms()
    # All visits, not just those with a boresight in the selected
    # tracts: visits are selected by the tract of the forced sources.
    visit_mjd = get_visit_info(butler, None)

    obj_ids, obj_g1, obj_g2, obj_sigma = load_object_shears(
        butler, tracts, args.shear_band, not args.include_stars
    )
    print(f"Loaded shear for {obj_ids.size:,} objects")

    wcs_cache = {}

    def wcs_getter(visit):
        if visit not in wcs_cache:
            summary = butler.get("visit_summary", visit=int(visit), instrument=args.instrument)
            wcs_cache[visit] = {int(row["id"]): row.getWcs() for row in summary}
        return wcs_cache[visit]

    writer = CatalogWriter(path, "objects")
    refs = butler.query_datasets("object_forced_source")
    n_chunks = len(refs)
    n_done = 0
    for i, ref in enumerate(refs):
        if ref.dataId["tract"] not in tracts:
            continue
        if args.max_chunks and n_done >= args.max_chunks:
            print(f"Stopping after {args.max_chunks} chunks as requested")
            break
        n_done += 1

        d = butler.get("object_forced_source", dataId=ref.dataId, parameters={"columns": FORCED_COLUMNS})
        data = process_forced_sources(
            d, transforms, visit_mjd, wcs_getter, obj_ids, obj_g1, obj_g2, obj_sigma
        )
        if len(data["ra"]) == 0:
            continue
        writer.append(data)
        print(f"Chunk {i + 1}/{n_chunks}: {len(data['ra']):,} rows, {writer.size:,} total")

    print(f"Wrote {writer.size:,} duplicated object rows to {path}")
    writer.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default="/repo/dp1", help="Butler repo (default: /repo/dp1)")
    parser.add_argument("--collections", default="LSSTComCam/DP1")
    parser.add_argument("--instrument", default="LSSTComCam")
    parser.add_argument("--output-dir", default=".")
    parser.add_argument(
        "--field",
        default="cosmology",
        choices=["cosmology", "all"] + list(DP1_TRACTS),
        help="Which field(s) to ingest (default: the three cosmology fields)",
    )
    parser.add_argument(
        "--tracts",
        type=int,
        nargs="+",
        default=None,
        help="Explicit tract IDs to ingest, overriding --field, e.g. --tracts 453. "
        "Note that the star catalog includes only visits whose boresight lands in "
        "these tracts, so a single tract selects fewer visits than its whole field.",
    )
    parser.add_argument(
        "--star-selection",
        default="psf_used",
        choices=["psf_used", "psf_reserved", "point_source", "all"],
    )
    parser.add_argument("--min-snr", type=float, default=20.0)
    parser.add_argument("--shear-band", default="i", help="Band for the coadd HSM shear")
    parser.add_argument("--include-stars", action="store_true", help="Keep non-extended objects in the duplicated table")
    parser.add_argument("--skip-stars", action="store_true", help="Skip the visit star catalog")
    parser.add_argument("--skip-objects", action="store_true", help="Skip the duplicated object catalog")
    parser.add_argument("--max-visits", type=int, default=0, help="Testing: stop the star catalog after N visits")
    parser.add_argument("--max-chunks", type=int, default=0, help="Testing: stop the duplicated table after N patches")
    args = parser.parse_args()

    from lsst.daf.butler import Butler

    os.makedirs(args.output_dir, exist_ok=True)
    butler = Butler(args.repo, collections=args.collections)
    tracts = args.tracts if args.tracts else choose_tracts(args.field)
    print(f"Selected tracts: {tracts}")

    if not args.skip_stars:
        ingest_visit_stars(butler, tracts, args)
    if not args.skip_objects:
        ingest_duplicated_objects(butler, tracts, args)


if __name__ == "__main__":
    main()
