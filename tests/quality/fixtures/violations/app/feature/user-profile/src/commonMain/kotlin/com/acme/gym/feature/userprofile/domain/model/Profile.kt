package com.acme.gym.feature.userprofile.domain.model

import io.ktor.client.HttpClient

data class Profile(val id: Long, val name: String, val client: HttpClient? = null)
