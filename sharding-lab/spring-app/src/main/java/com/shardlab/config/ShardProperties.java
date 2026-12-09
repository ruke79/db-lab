package com.shardlab.config;

import org.springframework.boot.context.properties.ConfigurationProperties;

import java.util.List;

@ConfigurationProperties(prefix = "app")
public record ShardProperties(List<ShardDef> shards, Ring ring) {

    public record ShardDef(String id, String url, String username, String password) {}

    public record Ring(int virtualNodes) {}
}
