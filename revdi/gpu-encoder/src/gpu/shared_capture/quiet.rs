// SPDX-License-Identifier: GPL-2.0-or-later
//! Copy a full 1080p capture and compare its visible RGB with the prior slot.

use super::super::{Buffer, DeviceContext};
use anyhow::{bail, ensure, Result};
use ash::vk;
use std::{io::Cursor, sync::Arc};

const SHADER: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/copy_compare.spv"));
const WIDTH: usize = 1920;
const HEIGHT: usize = 1080;

pub(super) struct QuietCopy {
    flag: Buffer,
    layout: vk::DescriptorSetLayout,
    pipeline_layout: vk::PipelineLayout,
    pool: vk::DescriptorPool,
    set: vk::DescriptorSet,
    pipeline: vk::Pipeline,
}

// SAFETY: The copier exclusively owns the mapped flag and descriptor set.
// It drains each submission before reading the flag, moving or dropping them.
unsafe impl Send for QuietCopy {}

impl QuietCopy {
    pub(super) fn new(ctx: Arc<DeviceContext>) -> Result<Self> {
        let mut result = Self {
            flag: Buffer::new(ctx, size_of::<u32>(), true)?,
            layout: vk::DescriptorSetLayout::null(),
            pipeline_layout: vk::PipelineLayout::null(),
            pool: vk::DescriptorPool::null(),
            set: vk::DescriptorSet::null(),
            pipeline: vk::Pipeline::null(),
        };
        unsafe {
            let d = &result.flag.ctx.device;
            let bindings = [0, 1, 2, 3].map(|binding| {
                vk::DescriptorSetLayoutBinding::default()
                    .binding(binding)
                    .descriptor_type(vk::DescriptorType::STORAGE_BUFFER)
                    .descriptor_count(1)
                    .stage_flags(vk::ShaderStageFlags::COMPUTE)
            });
            result.layout = d.create_descriptor_set_layout(
                &vk::DescriptorSetLayoutCreateInfo::default().bindings(&bindings),
                None,
            )?;
            let layouts = [result.layout];
            let ranges = [vk::PushConstantRange::default()
                .stage_flags(vk::ShaderStageFlags::COMPUTE)
                .size(size_of::<[u32; 2]>() as u32)];
            result.pipeline_layout = d.create_pipeline_layout(
                &vk::PipelineLayoutCreateInfo::default()
                    .set_layouts(&layouts)
                    .push_constant_ranges(&ranges),
                None,
            )?;
            let sizes = [vk::DescriptorPoolSize::default()
                .ty(vk::DescriptorType::STORAGE_BUFFER)
                .descriptor_count(bindings.len() as u32)];
            result.pool = d.create_descriptor_pool(
                &vk::DescriptorPoolCreateInfo::default()
                    .max_sets(1)
                    .pool_sizes(&sizes),
                None,
            )?;
            result.set = d.allocate_descriptor_sets(
                &vk::DescriptorSetAllocateInfo::default()
                    .descriptor_pool(result.pool)
                    .set_layouts(&layouts),
            )?[0];

            let words = ash::util::read_spv(&mut Cursor::new(SHADER))?;
            let module =
                d.create_shader_module(&vk::ShaderModuleCreateInfo::default().code(&words), None)?;
            let stage = vk::PipelineShaderStageCreateInfo::default()
                .stage(vk::ShaderStageFlags::COMPUTE)
                .module(module)
                .name(c"main");
            let pipelines = d.create_compute_pipelines(
                vk::PipelineCache::null(),
                &[vk::ComputePipelineCreateInfo::default()
                    .stage(stage)
                    .layout(result.pipeline_layout)],
                None,
            );
            d.destroy_shader_module(module, None);
            match pipelines {
                Ok(pipelines) => result.pipeline = pipelines[0],
                Err((pipelines, error)) => {
                    for pipeline in pipelines {
                        d.destroy_pipeline(pipeline, None);
                    }
                    bail!("creating capture copy and comparison pipeline: {error:?}");
                }
            }
        }
        Ok(result)
    }

    /// The caller handles ownership and visibility of all three frame buffers.
    /// Updating this descriptor set invalidates earlier recordings that used it.
    pub(super) fn record(
        &mut self,
        command: vk::CommandBuffer,
        input: vk::Buffer,
        prior: vk::Buffer,
        output: vk::Buffer,
        source_stride: usize,
        output_stride: usize,
    ) -> Result<()> {
        for stride in [source_stride, output_stride] {
            ensure!(
                (WIDTH * 4..=8192).contains(&stride) && stride.is_multiple_of(4),
                "unsupported capture comparison stride {stride}"
            );
        }
        ensure!(
            prior != output,
            "capture comparison requires distinct slots"
        );
        let infos = [
            (input, source_stride * HEIGHT),
            (prior, output_stride * HEIGHT),
            (output, output_stride * HEIGHT),
            (self.flag.raw, self.flag.size),
        ]
        .map(|(buffer, size)| {
            vk::DescriptorBufferInfo::default()
                .buffer(buffer)
                .range(size as u64)
        });
        let writes = [0_usize, 1, 2, 3].map(|i| {
            vk::WriteDescriptorSet::default()
                .dst_set(self.set)
                .dst_binding(i as u32)
                .descriptor_type(vk::DescriptorType::STORAGE_BUFFER)
                .buffer_info(std::slice::from_ref(&infos[i]))
        });
        let strides = [source_stride, output_stride].map(|s| ((s / 4) as u32).to_ne_bytes());
        let flag = vk::BufferMemoryBarrier::default()
            .buffer(self.flag.raw)
            .size(self.flag.size as u64)
            .src_queue_family_index(vk::QUEUE_FAMILY_IGNORED)
            .dst_queue_family_index(vk::QUEUE_FAMILY_IGNORED);
        unsafe {
            let d = &self.flag.ctx.device;
            d.update_descriptor_sets(&writes, &[]);
            d.cmd_fill_buffer(command, self.flag.raw, 0, self.flag.size as u64, 0);
            d.cmd_pipeline_barrier(
                command,
                vk::PipelineStageFlags::TRANSFER,
                vk::PipelineStageFlags::COMPUTE_SHADER,
                vk::DependencyFlags::empty(),
                &[],
                &[flag
                    .src_access_mask(vk::AccessFlags::TRANSFER_WRITE)
                    .dst_access_mask(vk::AccessFlags::SHADER_READ | vk::AccessFlags::SHADER_WRITE)],
                &[],
            );
            d.cmd_bind_pipeline(command, vk::PipelineBindPoint::COMPUTE, self.pipeline);
            d.cmd_bind_descriptor_sets(
                command,
                vk::PipelineBindPoint::COMPUTE,
                self.pipeline_layout,
                0,
                &[self.set],
                &[],
            );
            d.cmd_push_constants(
                command,
                self.pipeline_layout,
                vk::ShaderStageFlags::COMPUTE,
                0,
                strides.as_flattened(),
            );
            d.cmd_dispatch(command, WIDTH as u32 / 64, HEIGHT as u32 / 8, 1);
            // On an identical frame the fill is the only write to the flag.
            d.cmd_pipeline_barrier(
                command,
                vk::PipelineStageFlags::TRANSFER | vk::PipelineStageFlags::COMPUTE_SHADER,
                vk::PipelineStageFlags::HOST,
                vk::DependencyFlags::empty(),
                &[],
                &[flag
                    .src_access_mask(
                        vk::AccessFlags::TRANSFER_WRITE | vk::AccessFlags::SHADER_WRITE,
                    )
                    .dst_access_mask(vk::AccessFlags::HOST_READ)],
                &[],
            );
        }
        Ok(())
    }

    /// Read the coherent flag only after the capture fence has signalled.
    pub(super) fn identical(&self) -> Result<bool> {
        let changed = unsafe { self.flag.mapped.cast::<u32>().read() };
        ensure!(changed <= 1, "invalid capture comparison flag {changed}");
        Ok(changed == 0)
    }
}

impl Drop for QuietCopy {
    fn drop(&mut self) {
        // SharedCaptureCopier drains every submission, including on failure.
        unsafe {
            let d = &self.flag.ctx.device;
            d.destroy_pipeline(self.pipeline, None);
            d.destroy_descriptor_pool(self.pool, None);
            d.destroy_pipeline_layout(self.pipeline_layout, None);
            d.destroy_descriptor_set_layout(self.layout, None);
        }
    }
}
