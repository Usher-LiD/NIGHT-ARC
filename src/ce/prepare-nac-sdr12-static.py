"""Add the private fixed-geometry SDR422 fixture to a disposable T7 build."""
from pathlib import Path

source = Path("common_drivers/drivers/media/video_processor/video_composer/video_composer.c")
code = source.read_text()


def replace(old, new):
    global code
    if code.count(old) != 1:
        raise ValueError(f"Unexpected composer source at {old[:70]}")
    code = code.replace(old, new)


anchor = "static void set_frames_info(struct composer_dev *dev,"
replace(anchor, """/* Trial ABI, deliberately outside the Android HAL format space. */
#define NAC_SDR12_STATIC 0x4e414312
static int nac_sdr12_buffer(struct composer_dev *dev, struct frames_info_t *frames,
                            struct dma_buf **buf, phys_addr_t *addr)
{
    struct frame_info_t *f = frames->frame_info;
    struct dma_buf_attachment *attach;
    struct sg_table *sgt;
    struct dma_buf *db;
    unsigned int j;
    int err = 0;

    if (frames->frame_count > MXA_LAYER_COUNT)
        return -EINVAL;
    for (j = 0; j < frames->frame_count; j++)
        if (f[j].buffer_format == NAC_SDR12_STATIC)
            break;
    if (j == frames->frame_count)
        return 0;
    if (!capable(CAP_SYS_ADMIN) || frames->frame_count != 1 || dev->index ||
        !dev->composer_enabled || force_composer || f->type != 1 ||
        f->buffer_w != 3840 || f->buffer_h != 2160 ||
        f->crop_w != 3840 || f->crop_h != 2160 ||
        f->dst_w != 3840 || f->dst_h != 2160 ||
        f->transform || f->dst_x || f->dst_y || f->crop_x || f->crop_y ||
        f->reserved[0] || f->reserved[1] || f->source_type ||
        f->disp_fen_fd != (u32)-1)
        return -EINVAL;
    db = dma_buf_get(f->fd);
    if (IS_ERR(db))
        return PTR_ERR(db);
    if (strcmp(db->exp_name, "heap-codecmm") ||
        db->size != 3840UL * 2160 * 3) {
        err = -EINVAL;
        goto put;
    }
    attach = dma_buf_attach(db, ports[dev->index].pdev);
    if (IS_ERR(attach)) {
        err = PTR_ERR(attach);
        goto put;
    }
    sgt = dma_buf_map_attachment(attach, DMA_TO_DEVICE);
    if (IS_ERR(sgt)) {
        err = PTR_ERR(sgt);
    } else {
        /* Only the fixed, contiguous codecmm exporter above is accepted. */
        if (sgt->orig_nents != 1 || sgt->sgl->length < db->size ||
            sgt->sgl->offset || !sg_phys(sgt->sgl))
            err = -EINVAL;
        else
            *addr = sg_phys(sgt->sgl);
        dma_buf_unmap_attachment(attach, sgt, DMA_TO_DEVICE);
    }
    dma_buf_detach(db, attach);
put:
    if (err)
        dma_buf_put(db);
    else
        *buf = db;
    return err;
}

""" + anchor)
replace("static void set_frames_info(struct composer_dev *dev,\n\t\t\t    struct frames_info_t *frames_info)",
        "static void set_frames_info(struct composer_dev *dev,\n"
        "                            struct frames_info_t *frames_info,\n"
        "                            struct dma_buf *probe, phys_addr_t probe_addr)")
replace("file_vf = fget(frames_info->frame_info[j].fd);",
        "file_vf = probe ? get_file(probe->file) : fget(frames_info->frame_info[j].fd);")
replace("get_dma_phy_addr(frames_info->frame_info[j].fd, dev->index);",
        "probe ? probe_addr : get_dma_phy_addr(frames_info->frame_info[j].fd, dev->index);")
replace("set_frames_info(dev, &frames_info);", """struct dma_buf *probe = NULL;
            phys_addr_t addr = 0;

            ret = nac_sdr12_buffer(dev, &frames_info, &probe, &addr);
            if (ret)
                return ret;
            set_frames_info(dev, &frames_info, probe, addr);
            if (probe)
                dma_buf_put(probe);""")
# The selector also occurs in the submit function below its use in the worker.
code = code.replace("#define NAC_SDR12_STATIC 0x4e414312\n", "")
replace("static unsigned long get_dma_phy_addr(",
        "#define NAC_SDR12_STATIC 0x4e414312\n\nstatic unsigned long get_dma_phy_addr(")
anchor = "\t\t\tif (usage == UVM_USAGE_IMAGE_PLAY)"
replace(anchor, """            if (frame_info->buffer_format == NAC_SDR12_STATIC) {
                vf->type = VIDTYPE_VIU_SINGLE_PLANE | VIDTYPE_VIU_FIELD |
                           VIDTYPE_VIU_422 | VIDTYPE_PROGRESSIVE;
                vf->bitdepth = BITDEPTH_Y12 | BITDEPTH_U12 | BITDEPTH_V12;
                vf->plane_num = 1;
                vf->canvas0_config[0].width = 3840 * 3;
                vf->canvas0_config[0].block_mode = CANVAS_BLKMODE_LINEAR;
                vf->canvas0_config[0].endian = 0;
                memset(&vf->canvas0_config[1], 0, sizeof(vf->canvas0_config[1]));
                vf->signal_type = BIT(29) | BIT(24) | (9 << 16) | (1 << 8) | 9;
                vf->source_type = VFRAME_SOURCE_TYPE_OTHERS;
                pr_info_ratelimited("nac_sdr12_static: pitch=%u bits=%x signal=%x\\n",
                                    vf->canvas0_config[0].width, vf->bitdepth, vf->signal_type);
            }
""" + anchor)
source.write_text(code)
