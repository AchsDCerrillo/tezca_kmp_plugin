package com.acme.gym.feature.userprofile.data.remote

import kotlinx.serialization.Serializable

@Serializable
class ProfileDto(val id: Long, val name: String)
